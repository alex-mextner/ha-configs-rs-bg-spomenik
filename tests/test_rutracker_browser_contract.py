"""Exercise accepted URL evidence across the real PC producer and HA consumer."""

# Exercise real stdlib unittest assertions in the existing nonpackage harness.
# ruff: noqa: INP001, PT009
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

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
                self.assertEqual(result["user_agent"], payload["user_agent"])
                self.assertEqual(
                    payload["user_agent"],
                    browser.evaluations[-1]["result"]["user_agent"],
                )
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


class AuthenticationSessionTests(unittest.IsolatedAsyncioTestCase):
    """Exercise atomic headers and real request paths using only synthetic transport."""

    def setUp(self) -> None:
        behavior = runpy.run_path(str(TESTS / "test_rutracker_search_behavior.py"))
        self.consumer = behavior["load_subject"]()
        self.auth = getattr(self.consumer, "authentication", None)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "rutracker.cookies"
        self.cfg = {
            "cookies_file": str(self.path),
            "user_agent": "StaleConfiguredBrowser/1.0",
            "rutracker_url": "https://rutracker.org/forum",
            "host_login_url": "http://bridge.invalid/rutracker/login",
            "host_actions_token": "fixture-only-host-token",
            "unrelated_preference": "keep",
        }

        async def executor(function: Any, *args: Any) -> Any:
            return function(*args)

        self.hass = SimpleNamespace(
            data={self.consumer.DOMAIN: {"config": self.cfg}},
            async_add_executor_job=executor,
        )
        self.consumer._publish_progress = Mock()
        self.cookie = "bb_session=synthetic-authenticated-cookie"
        self.user_agent = "FixtureAuthenticatedBrowser/1.0"

    @staticmethod
    def context(response: Any) -> Any:
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        return context

    def get_session(
        self, body: bytes = b"<html><title>Fixture search</title></html>"
    ) -> Any:
        response = SimpleNamespace(
            status=200,
            read=AsyncMock(return_value=body),
            headers={"Content-Type": "text/html; charset=utf-8"},
        )
        session = SimpleNamespace(get=Mock(return_value=self.context(response)))
        self.consumer.async_get_clientsession.return_value = session
        return session

    def save_pair(self) -> None:
        self.auth.write_auth_session(str(self.path), self.cookie, self.user_agent)

    async def login_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Use the real login service with only its external HTTP reply replaced."""
        response = SimpleNamespace(
            status=200, text=AsyncMock(return_value=json.dumps(payload))
        )
        self.consumer.async_get_clientsession.return_value = SimpleNamespace(
            post=Mock(return_value=self.context(response))
        )
        return await self.consumer._handle_login(
            self.hass,
            SimpleNamespace(
                data={
                    "method": "browser",
                    "username": "FixtureUser",
                    "password": "fixture-only",
                }
            ),
        )

    async def seed_previous_login(self) -> None:
        """Seed through the same old/new public login path for causal regressions."""
        result = await self.login_payload(
            {
                "ok": True,
                "authenticated": True,
                "url": FORUM_URL,
                "title": "Fixture forum",
                "cookie_header": self.cookie,
                "user_agent": self.user_agent,
            }
        )
        self.assertIs(result["ok"], True)

    async def test_stored_pair_wins_over_stale_cfg_on_real_search_request(self) -> None:
        """A saved session overrides an already merged stale UA without editing cfg."""
        await self.seed_previous_login()
        before_cfg = dict(self.cfg)
        session = self.get_session()
        call = SimpleNamespace(
            data={
                "query": "Fixture Movie",
                "media_type": "movies",
                "max_results": 8,
                "verify_mode": "quick",
                "min_seeders": 1,
            }
        )
        response = await self.consumer._handle_search(self.hass, call)
        self.assertNotEqual(response.get("status"), "error")
        session.get.assert_called_once()
        request = session.get.call_args
        self.assertIn("/tracker.php?", request.args[0])
        self.assertEqual(request.kwargs["headers"]["Cookie"], self.cookie)
        self.assertEqual(request.kwargs["headers"]["User-Agent"], self.user_agent)
        self.assertEqual(self.cfg, before_cfg)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    async def test_direct_topic_and_dl_alias_use_the_same_saved_pair(self) -> None:
        """A dl.php alias resolves to the existing topic-to-magnet path."""
        self.save_pair()
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        body = (
            '<html><title>Fixture movie</title><a href="' + magnet + '">link</a></html>'
        ).encode()
        session = self.get_session(body)
        topic = self.consumer._topic_id_from_url(
            "https://rutracker.org/forum/dl.php?t=12345"
        )
        self.assertEqual(topic, "12345")
        selection = {
            "topic_id": topic,
            "title": "Fixture Movie",
            "magnet": "",
            "media_type": "",
        }
        await self.consumer._fetch_add_selection(self.hass, session, selection)
        request = session.get.call_args
        self.assertEqual(
            request.args[0], "https://rutracker.org/forum/viewtopic.php?t=12345"
        )
        self.assertEqual(request.kwargs["headers"]["Cookie"], self.cookie)
        self.assertEqual(request.kwargs["headers"]["User-Agent"], self.user_agent)
        self.assertEqual(selection["magnet"], magnet)
        session.get.assert_called_once()

    async def test_incomplete_browser_login_preserves_previous_pair_and_preferences(
        self,
    ) -> None:
        """Missing, oversized and header-unsafe metadata never replaces valid credentials."""
        await self.seed_previous_login()
        original, before_cfg = self.path.read_bytes(), dict(self.cfg)
        invalid = (
            None,
            42,
            {},
            "",
            " ",
            " UA/1",
            "UA/1 ",
            "UA\r\nInjected: yes",
            "UA\x00",
            "UA\x7f",
            "Браузер",
            "U" * 1025,
        )
        for user_agent in invalid:
            with self.subTest(user_agent=user_agent):
                payload = {
                    "ok": True,
                    "authenticated": True,
                    "url": FORUM_URL,
                    "title": "Fixture forum",
                    "cookie_header": "bb_session=replacement",
                    "user_agent": user_agent,
                }
                response = SimpleNamespace(
                    status=200, text=AsyncMock(return_value=json.dumps(payload))
                )
                self.consumer.async_get_clientsession.return_value = SimpleNamespace(
                    post=Mock(return_value=self.context(response))
                )
                call = SimpleNamespace(
                    data={
                        "method": "browser",
                        "username": "FixtureUser",
                        "password": "fixture-only",
                    }
                )
                result = await self.consumer._handle_login(self.hass, call)
                self.assertIs(result["ok"], False)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(self.cfg, before_cfg)
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        for cookie_header in (
            ["bb_session=replacement"],
            {"cookie": "bb_session=replacement"},
        ):
            with self.subTest(cookie_type=type(cookie_header).__name__):
                payload = {
                    "ok": True,
                    "authenticated": True,
                    "url": FORUM_URL,
                    "cookie_header": cookie_header,
                    "user_agent": self.user_agent,
                }
                result = await self.login_payload(payload)
                self.assertIs(result["ok"], False)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(self.cfg, before_cfg)
                direct = await self.consumer._store_login_cookies(
                    self.hass, self.cfg, payload, []
                )
                self.assertIs(direct["ok"], False)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    async def test_valid_browser_login_publishes_one_complete_pair(self) -> None:
        """The production consumer commits cookies and UA from the same accepted reply."""
        payload = {
            "ok": True,
            "authenticated": True,
            "url": FORUM_URL,
            "title": "Fixture forum",
            "cookie_header": self.cookie,
            "user_agent": self.user_agent,
        }
        response = SimpleNamespace(
            status=200, text=AsyncMock(return_value=json.dumps(payload))
        )
        self.consumer.async_get_clientsession.return_value = SimpleNamespace(
            post=Mock(return_value=self.context(response))
        )
        call = SimpleNamespace(
            data={
                "method": "browser",
                "username": "FixtureUser",
                "password": "fixture-only",
            }
        )
        result = await self.consumer._handle_login(self.hass, call)
        self.assertIs(result["ok"], True)
        self.assertEqual(
            self.auth.read_auth_session(str(self.path)), (self.cookie, self.user_agent)
        )
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    async def test_request_snapshot_cannot_mix_two_login_generations(self) -> None:
        """A later login changes the next request, not a previously captured pair."""
        self.save_pair()
        request_cfg, cookie = await self.consumer.async_read_request_session(
            self.hass, self.cfg
        )
        self.auth.write_auth_session(
            str(self.path), "bb_session=new", "NextBrowser/2.0"
        )
        session = self.get_session()
        await self.consumer._http_get_text(
            session, request_cfg, FORUM_URL, cookie_header=cookie
        )
        headers = session.get.call_args.kwargs["headers"]
        self.assertEqual(
            (headers["Cookie"], headers["User-Agent"]), (self.cookie, self.user_agent)
        )
        next_cfg, next_cookie = await self.consumer.async_read_request_session(
            self.hass, self.cfg
        )
        self.assertEqual(
            (next_cookie, next_cfg["user_agent"]), ("bb_session=new", "NextBrowser/2.0")
        )

    async def test_legacy_cookie_formats_keep_the_previous_configured_user_agent(
        self,
    ) -> None:
        for content in (
            "bb_session=legacy\n",
            "# Netscape\nrutracker.org\tTRUE\t/\tFALSE\t0\tbb_session\tlegacy\n",
            " \nbb_session=legacy\n",
            "  # Netscape\nrutracker.org\tTRUE\t/\tFALSE\t0\tbb_session\tlegacy\n",
            "# Netscape\nrutracker.org\tTRUE\t/\tFALSE\t0\tbb_session\tlegacy\n \t \n",
        ):
            with self.subTest(content=content):
                self.path.write_text(content)
                request_cfg, cookie = await self.consumer.async_read_request_session(
                    self.hass, self.cfg
                )
                self.assertEqual(cookie, "bb_session=legacy")
                self.assertEqual(
                    request_cfg["user_agent"], "StaleConfiguredBrowser/1.0"
                )
                self.assertEqual(request_cfg["unrelated_preference"], "keep")
        for newline in ("\n", "\r\n", "\r"):
            with self.subTest(newline=repr(newline)):
                content = f"bb_session=one{newline}other=two{newline}"
                self.path.write_bytes(content.encode())
                request_cfg, cookie = await self.consumer.async_read_request_session(
                    self.hass, self.cfg
                )
                self.assertEqual(cookie, "bb_session=one; other=two")
                self.assertEqual(
                    request_cfg["user_agent"], "StaleConfiguredBrowser/1.0"
                )
                self.assertEqual(request_cfg["unrelated_preference"], "keep")
        for content, expected in (
            ("#pref=1; bb_session=legacy\n", "#pref=1; bb_session=legacy"),
            ("\tbb_session=legacy\t\n", "bb_session=legacy"),
            (
                "# Netscape\nrutracker.org\tFALSE\t/\tFALSE\t\tbb_session\tlegacy\n",
                "bb_session=legacy",
            ),
            (
                "# Netscape\nrutracker.org\tTRUE\t/\tFALSE\t0\tbb_session\tlegacy\n"
                "rutracker.org\tTRUE\t/\tFALSE\t0\tother\t\n",
                "bb_session=legacy; other=",
            ),
            (
                " \n  # Netscape\nrutracker.org\tTRUE\t/\tFALSE\t0\tbb_session\tlegacy\n"
                "rutracker.org\tTRUE\t/\tFALSE\t0\tother\t\n \t \n",
                "bb_session=legacy; other=",
            ),
        ):
            with self.subTest(content=content):
                self.path.write_text(content)
                request_cfg, cookie = await self.consumer.async_read_request_session(
                    self.hass, self.cfg
                )
                self.assertEqual(cookie, expected)
                self.assertEqual(
                    request_cfg["user_agent"], "StaleConfiguredBrowser/1.0"
                )
                self.assertEqual(request_cfg["unrelated_preference"], "keep")

    def test_failed_atomic_publication_preserves_the_previous_complete_record(
        self,
    ) -> None:
        self.save_pair()
        original = self.path.read_bytes()
        with patch.object(
            self.auth.os, "replace", side_effect=OSError("fixture replacement refused")
        ):
            with self.assertRaises(OSError):
                self.auth.write_auth_session(
                    str(self.path), "bb_session=new", "NextBrowser/2.0"
                )
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_corrupt_or_incomplete_new_record_never_falls_back_to_stale_user_agent(
        self,
    ) -> None:
        for record in (
            {"version": 1, "cookie_header": self.cookie},
            {"version": 1, "cookie_header": self.cookie, "user_agent": "bad\nheader"},
        ):
            with self.subTest(record=record):
                self.path.write_text(json.dumps(record))
                with self.assertRaises(self.auth.SessionReadError):
                    self.auth.read_auth_session(str(self.path))

    async def test_committed_login_reports_directory_sync_failure_without_rollback(
        self,
    ) -> None:
        """Post-replace durability failure is a committed login with a fixed warning."""
        self.save_pair()
        original, before_cfg = self.path.read_bytes(), dict(self.cfg)
        replacement = {
            "ok": True,
            "authenticated": True,
            "url": FORUM_URL,
            "cookie_header": "bb_session=replacement",
            "user_agent": "NextBrowser/2.0",
        }
        with patch.object(
            self.auth.os,
            "fsync",
            side_effect=[None, OSError("fixture directory sync refused")],
        ) as sync:
            result = await self.login_payload(replacement)
        self.assertEqual(sync.call_count, 2)
        self.assertIs(result["ok"], True)
        self.assertIs(result["session_committed"], True)
        self.assertIs(result["durability_confirmed"], False)
        self.assertEqual(
            result["warning"], "session_committed_directory_sync_unconfirmed"
        )
        self.assertNotEqual(self.path.read_bytes(), original)
        self.assertEqual(
            self.auth.read_auth_session(str(self.path)),
            (replacement["cookie_header"], replacement["user_agent"]),
        )
        self.assertEqual(self.cfg, before_cfg)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    async def test_corrupt_session_blocks_search_and_direct_topic_without_transport(
        self,
    ) -> None:
        """Typed errors stop both authenticated HTTP and torrent creation paths."""
        before_cfg = dict(self.cfg)
        for content in (
            b'{"version": 1, "cookie_header": "bb_session=synthetic-private-session-marker"}',
            b'{"version": invalid-json-synthetic-private-session-marker',
            b'{"n":' * 1100 + b'"synthetic-private-session-marker"' + b"}" * 1100,
            (
                b'[{"version":1,"cookie_header":'
                b'"bb_session=synthetic-private-session-marker",'
                b'"user_agent":"Browser/1"}]'
            ),
            b'"bb_session=synthetic-private-session-marker"',
            b"true",
            b"bb_session=synthetic-private-session-marker\x00",
            (
                b"# Netscape\nrutracker.org\tTRUE\t/\tFALSE\t0\tbad=name\t"
                b"synthetic-private-session-marker\n"
            ),
        ):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                session = self.get_session()
                self.consumer._transmission_rpc = AsyncMock()
                search = await self.consumer._handle_search(
                    self.hass,
                    SimpleNamespace(
                        data={
                            "query": "Fixture Movie",
                            "media_type": "movies",
                            "max_results": 8,
                            "verify_mode": "quick",
                            "min_seeders": 1,
                        }
                    ),
                )
                self.assertEqual(search["status"], "error")
                self.assertEqual(search["error_code"], "login_required")
                added = await self.consumer._handle_add(
                    self.hass,
                    SimpleNamespace(
                        data={
                            "magnet": "https://rutracker.org/forum/dl.php?t=12345",
                            "paused": False,
                        }
                    ),
                )
                self.assertIs(added["ok"], False)
                self.assertEqual(added["error_code"], "login_required")
                session.get.assert_not_called()
                self.consumer._transmission_rpc.assert_not_awaited()
                self.assertEqual(self.path.read_bytes(), content)
                self.assertEqual(self.cfg, before_cfg)
                self.assertNotIn(
                    "synthetic-private-session-marker", json.dumps([search, added])
                )

    async def test_normal_http_login_exports_its_actual_request_user_agent(
        self,
    ) -> None:
        """The nonbrowser login remains compatible with atomic session persistence."""
        login_html = b'<form action="login.php"><input name="login_username"><input name="login_password"></form>'
        forum_html = b'<a href="login.php?logout=1">Logout</a>'
        login_response = SimpleNamespace(
            status=200,
            read=AsyncMock(return_value=login_html),
            headers={"Content-Type": "text/html"},
        )
        forum_response = SimpleNamespace(
            status=200,
            read=AsyncMock(return_value=forum_html),
            headers={"Content-Type": "text/html"},
            url=FORUM_URL,
        )
        session = SimpleNamespace(
            get=Mock(return_value=self.context(login_response)),
            post=Mock(return_value=self.context(forum_response)),
        )
        client = Mock(return_value=self.context(session))
        self.consumer.aiohttp.ClientSession = client
        self.consumer.aiohttp.CookieJar = Mock()
        self.consumer._cookie_header_from_jar = Mock(return_value=self.cookie)
        result = await self.consumer._login_http(
            self.cfg, "FixtureUser", "fixture-only"
        )
        self.assertIs(result["ok"], True)
        self.assertEqual(result["user_agent"], self.cfg["user_agent"])
        self.assertEqual(
            client.call_args.kwargs["headers"]["User-Agent"], result["user_agent"]
        )
        self.assertEqual(
            session.post.call_args.kwargs["headers"]["User-Agent"], result["user_agent"]
        )
        stored = await self.consumer._store_login_cookies(
            self.hass, self.cfg, result, []
        )
        self.assertIs(stored["ok"], True)
        self.assertEqual(
            self.auth.read_auth_session(str(self.path)),
            (self.cookie, result["user_agent"]),
        )


if __name__ == "__main__":
    unittest.main()
