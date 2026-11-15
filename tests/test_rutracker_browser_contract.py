"""Exercise accepted URL evidence across the real PC producer and HA consumer."""

# Exercise real stdlib unittest assertions in the existing nonpackage harness.
# ruff: noqa: INP001, PT009
import json
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

TESTS = Path(__file__).resolve().parent
FORUM_URL = "https://rutracker.org/forum/index.php"
LOGIN_URL = "https://rutracker.org/forum/login.php"


class BrowserConsumerContractTests(unittest.IsolatedAsyncioTestCase):
    """Pass actual offline producer replies through the unchanged HA consumer."""

    def setUp(self) -> None:
        """Load only synthetic browser transport and external HA boundaries."""
        self.dom = runpy.run_path(str(TESTS / "test_pc_login_dom.py"))
        behavior = runpy.run_path(str(TESTS / "test_rutracker_search_behavior.py"))
        self.consumer = behavior["load_subject"]()
        harness = self.dom["LoginDomTests"]
        harness.setUpClass()
        self.producer = harness()
        self.producer.setUp()

    async def consume(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Deliver a reply through the production HTTP-response consumer."""
        response = SimpleNamespace(
            status=200,
            text=AsyncMock(return_value=json.dumps(payload)),
        )
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        post = Mock(return_value=context)
        self.consumer.async_get_clientsession.return_value = SimpleNamespace(post=post)
        result = await self.consumer._login_with_host_browser(
            SimpleNamespace(data={}),
            {
                "host_login_url": "http://bridge.invalid/rutracker/login",
                "host_actions_token": "synthetic-host-token",
            },
            self.dom["USERNAME"],
            self.dom["PASSWORD"],
        )
        post.assert_called_once()
        return result

    async def test_real_producer_waits_for_accepted_forum_redirect(self) -> None:
        """Keep polling a login-page marker until the same session reaches the forum."""
        page = self.dom["Page"]
        marker = self.dom["MARKER"]
        for delayed in (False, True):
            with self.subTest(delayed=delayed):
                accepted = page(marker, url=FORUM_URL)
                states = (
                    (page(marker, url=LOGIN_URL), accepted) if delayed else (accepted,)
                )
                payload, browser = self.producer.login(page(self.dom["FORM"]), states)
                result = await self.consume(payload)
                self.assertIs(result["ok"], expr2=True)
                self.assertIs(payload["authenticated"], expr2=True)
                self.assertEqual(payload["url"], FORUM_URL)
                self.assertEqual(result["cookie_header"], payload["cookie_header"])
                self.assertEqual(browser.cookie_reads, 1)
                self.assertEqual(browser.status_evaluations, 2 if delayed else 1)
                self.assertIs(
                    browser.evaluations[1]["result"]["authenticated"],
                    not delayed,
                )
                self.assertEqual(browser.evaluations[-1]["result"]["url"], FORUM_URL)

    async def test_marker_without_redirect_remains_unconfirmed_without_cookies(
        self,
    ) -> None:
        """Expire within the existing status deadline and retain a typed refusal."""
        page = self.dom["Page"]
        waiting = page(self.dom["MARKER"], url=LOGIN_URL)
        payload, browser = self.producer.login(page(self.dom["FORM"]), (waiting,))
        result = await self.consume(payload)
        self.assertIs(payload["ok"], expr2=False)
        self.assertIs(payload["authenticated"], expr2=False)
        self.assertEqual(payload["error"], "login_not_confirmed")
        self.assertEqual(browser.cookie_reads, 0)
        self.assertGreater(browser.status_evaluations, 1)
        self.assertLessEqual(browser.clock.now - 1000, 25)
        self.assertNotIn("cookie_header", payload)
        self.assertIs(result["ok"], expr2=False)
        self.assertEqual(result["error"], "login_not_confirmed")
        self.assertNotIn("cookie_header", result)

    async def test_consumer_still_refuses_authenticated_login_page_reply(self) -> None:
        """Keep the consumer guard for an invalid URL in an otherwise valid reply."""
        page = self.dom["Page"]
        accepted = page(self.dom["MARKER"], url=FORUM_URL)
        payload, browser = self.producer.login(accepted, (accepted,))
        self.assertIs(payload["authenticated"], expr2=True)
        self.assertEqual(browser.cookie_reads, 1)
        invalid_reply = {**payload, "url": LOGIN_URL}
        result = await self.consume(invalid_reply)
        self.assertIs(result["ok"], expr2=False)
        self.assertNotIn("cookie_header", result)
        self.assertEqual(
            result["error"],
            "RuTracker still shows the login page; login was not confirmed.",
        )


if __name__ == "__main__":
    unittest.main()
