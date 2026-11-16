"""Retain observed provider failures when the shared detail deadline expires."""

# Preserve the repository's nonpackage unittest harness and real assertions.
# ruff: noqa: INP001, PT009, PT027
from __future__ import annotations

import asyncio
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

fixture = SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_search_behavior.py")))
)


class DetailDeadlineTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the complete search handler with deterministic pending HTTP tasks."""

    def setUp(self) -> None:
        """Load production and replace only external request boundaries."""
        self.subject = fixture.load_subject()
        self.hass = SimpleNamespace(
            data={
                self.subject.DOMAIN: {
                    "config": {
                        self.subject.CONF_RUTRACKER_URL: "https://example.invalid"
                    }
                }
            }
        )
        self.call = SimpleNamespace(
            data={
                "query": "Example",
                "media_type": "movies",
                "max_results": 8,
                "verify_mode": "quick",
                "verify_limit": 5,
                "verify_timeout": 25,
                "min_seeders": 1,
            }
        )
        self.subject.async_read_request_session = AsyncMock(
            side_effect=lambda _hass, cfg: (dict(cfg), "present")
        )
        self.subject._publish_progress = Mock()
        self.subject._transmission_rpc = AsyncMock()
        self.started = asyncio.Event()
        self.denied = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.never = asyncio.Event()

    def prepare(self, *, ready: bool, denial: bool = True) -> None:
        """Start a pending request before another request observes the denial."""
        candidate = self.subject.Candidate
        rows = [
            candidate(
                "2", "Example pending 1080p", forum_id=313, size="8 GB", seeders=10
            ),
        ]
        if ready:
            rows.insert(
                0,
                candidate(
                    "1",
                    "Example ready 1080p",
                    forum_id=313,
                    size="8 GB",
                    seeders=10,
                    magnet="magnet:?xt=urn:btih:" + "a" * 40,
                ),
            )
        if denial:
            rows.append(
                candidate(
                    "3", "Example denied 1080p", forum_id=313, size="8 GB", seeders=10
                )
            )
        self.subject._search_tracker_page = AsyncMock(return_value=rows)
        self.subject._http_get_text = AsyncMock(side_effect=self.request)

    async def request(
        self, _session: Any, _config: Any, url: str, **_kwargs: Any
    ) -> str:
        """Never contact a provider; synchronize the failure before cancellation."""
        if url.endswith("t=3"):
            await self.started.wait()
            self.denied.set()
            code = "access_blocked"
            raise self.subject.TrackerRequestError(code, http_status=403)
        self.started.set()
        try:
            await self.never.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return ""

    async def finish_with_timeout(self) -> dict[str, Any]:
        """Use the production shared timeout with a small deterministic budget."""
        with patch.object(self.subject, "TOPIC_DETAILS_TIMEOUT_SECONDS", 0.03):
            response = await self.subject._handle_search(self.hass, self.call)
        self.assertTrue(self.cancelled.is_set())
        self.subject._transmission_rpc.assert_not_awaited()
        return response

    async def test_observed_denial_survives_timeout_with_usable_partial_rows(
        self,
    ) -> None:
        """A known 403 cannot turn into successful empty or partial completion."""
        self.prepare(ready=True)
        response = await self.finish_with_timeout()
        self.assertTrue(self.denied.is_set())
        self.assertEqual(response["status"], "error")
        self.assertEqual(response["error_code"], "access_blocked")
        self.assertEqual(response["http_status"], 403)
        self.assertTrue(response["partial_results"])
        self.assertTrue(self.subject._search_results_ready(response))
        rows = {row["id"]: row for row in response["results"]}
        self.assertTrue(rows["rt-1"]["downloadable"])
        self.assertFalse(rows["rt-2"]["downloadable"])
        self.assertFalse(rows["rt-3"]["downloadable"])
        self.assertIn("HTTP 403", rows["rt-3"]["disabled_reason"])
        self.assertIn(response["message"], response["notes"])
        self.assertIn("rt-1", response["_cache"])

    async def test_observed_denial_wins_when_no_row_is_usable(self) -> None:
        """The recorded HTTP failure also survives cancellation without a magnet."""
        self.prepare(ready=False)
        response = await self.finish_with_timeout()
        self.assertTrue(self.denied.is_set())
        self.assertEqual(response["error_code"], "access_blocked")
        self.assertEqual(response["http_status"], 403)
        self.assertEqual(response["status"], "error")
        self.assertFalse(self.subject._search_results_ready(response))

    async def test_external_cancellation_is_not_converted_to_provider_failure(
        self,
    ) -> None:
        """A cancelled search stays cancelled even after an observed access error."""
        self.prepare(ready=True)
        operation = asyncio.create_task(
            self.subject._handle_search(self.hass, self.call)
        )
        try:
            await asyncio.wait_for(self.denied.wait(), timeout=0.3)
            operation.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await operation
            self.assertTrue(self.cancelled.is_set())
        finally:
            if not operation.done():
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)

    async def test_plain_partial_timeout_keeps_existing_completion_semantics(
        self,
    ) -> None:
        """Without an observed denial, retain the ready result and timeout note."""
        self.prepare(ready=True, denial=False)
        response = await self.finish_with_timeout()
        self.assertEqual(response["status"], "done")
        self.assertEqual(response["error_code"], "")
        self.assertEqual(response["selected_result_id"], "rt-1")
        self.assertTrue(response["notes"])
        self.assertTrue(response["_cache"]["rt-1"]["downloadable"])


if __name__ == "__main__":
    unittest.main()
