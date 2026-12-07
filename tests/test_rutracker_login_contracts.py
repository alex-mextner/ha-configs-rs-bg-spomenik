"""Keep merged login routing and authentication evidence safe with offline mocks."""

from __future__ import annotations

import secrets
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components import rutracker_transmission as rt

LOGIN_FORM = '<input name="login_username"><input name="login_password">'
LOGOUT_CONTROL = '<a href="login.php?logout=1">Sign out</a>'


class LoginContractTests(unittest.IsolatedAsyncioTestCase):
    """Exercise route selection and result classification without network access."""

    def setUp(self) -> None:
        self.cfg = {
            rt.CONF_RUTRACKER_URL: "https://tracker.invalid/forum",
            rt.CONF_FLARESOLVERR_URL: "http://solver.invalid/v1",
        }
        self.credentials = SimpleNamespace(
            username="fixture", password=secrets.token_urlsafe(16)
        )
        self.private_value = secrets.token_urlsafe(16)

    async def test_http_method_does_not_use_configured_alternative(self) -> None:
        hass = SimpleNamespace(data={rt.DOMAIN: {"config": self.cfg}})
        rejected = {
            "ok": False,
            "method": "http",
            "status": "requires_user_verification",
            "error": "Fixture access denial",
            "requires_user_verification": True,
        }
        for data in (
            {"method": "http"},
            {},
            rt.LOGIN_SCHEMA({}),
            rt.LOGIN_SCHEMA({"method": "http"}),
        ):
            with (
                self.subTest(data=data),
                patch.object(
                    rt,
                    "_resolve_login_credentials",
                    AsyncMock(
                        return_value=(self.credentials, {"password_save_ok": True})
                    ),
                ),
                patch.object(
                    rt, "_login_http", AsyncMock(return_value=rejected)
                ) as direct,
                patch.object(
                    rt, "_login_flaresolverr", AsyncMock(return_value=rejected)
                ) as alternative,
                patch.object(rt, "_login_with_host_browser", AsyncMock()) as browser,
                patch.object(rt, "_store_login_cookies", AsyncMock()) as store,
            ):
                result = await rt._handle_login(hass, SimpleNamespace(data=data))
            self.assertFalse(result["ok"])
            self.assertEqual(result["method"], "http")
            self.assertEqual(result["attempts"], [rejected])
            self.assertTrue(result["requires_user_verification"])
            direct.assert_awaited_once()
            alternative.assert_not_awaited()
            browser.assert_not_awaited()
            store.assert_not_awaited()

    async def login_with_response(self, final, *, login_page=LOGIN_FORM) -> Any:
        with (
            patch.object(rt.aiohttp, "ClientSession", MagicMock()),
            patch.object(
                rt,
                "_flaresolverr_request",
                AsyncMock(
                    side_effect=[
                        {"status": 200, "response": login_page, "cookies": []},
                        final,
                    ]
                ),
            ) as request,
        ):
            result = await rt._login_flaresolverr(
                self.cfg, self.credentials.username, self.credentials.password
            )
        return result, request

    async def test_cookies_require_positive_final_authentication_evidence(self) -> None:
        cases = (
            (200, "<p>Ordinary page</p>", "unverified"),
            (200, "<p>login.php?logout=1</p>", "unverified"),
            (200, LOGIN_FORM + LOGOUT_CONTROL, "expired"),
            (
                200,
                "<title>Just a moment...</title>"
                '<script src="/cdn-cgi/challenge-platform/"></script>' + LOGOUT_CONTROL,
                "requires_user_verification",
            ),
            (403, LOGOUT_CONTROL, "blocked"),
            (None, LOGOUT_CONTROL, "network_error"),
        )
        for status, html, expected in cases:
            with self.subTest(status=status, state=expected):
                result, request = await self.login_with_response(
                    {
                        "status": status,
                        "response": html,
                        "cookies": [{"name": "session", "value": self.private_value}],
                    }
                )
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], expected)
                self.assertEqual(
                    result["requires_user_verification"],
                    expected == "requires_user_verification",
                )
                self.assertEqual(request.await_count, 2)
                self.assertNotIn("cookie_header", result)
                self.assertNotIn(self.private_value, str(result))

    async def test_authenticated_page_and_cookies_are_both_required(self) -> None:
        for cookies in ([], [{"name": "session", "value": self.private_value}]):
            with self.subTest(has_cookie=bool(cookies)):
                result, _request = await self.login_with_response(
                    {"status": 200, "response": LOGOUT_CONTROL, "cookies": cookies}
                )
                self.assertEqual(result["ok"], bool(cookies))
                if cookies:
                    self.assertEqual(
                        result["cookie_header"], "session=" + self.private_value
                    )
                else:
                    self.assertNotIn("cookie_header", result)

    async def test_cross_origin_form_never_receives_credentials(self) -> None:
        result, request = await self.login_with_response(
            {},
            login_page='<form action="https://other.invalid/login.php">'
            + LOGIN_FORM
            + "</form>",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "login_failed")
        request.assert_awaited_once()
        self.assertNotIn("post_data", request.await_args.kwargs)

    async def test_service_error_never_includes_response_or_cookie_values(self) -> None:
        for status, result in (
            (
                200,
                {
                    "status": "error",
                    "message": self.private_value,
                    "solution": {"cookies": [{"value": self.private_value}]},
                },
            ),
            (502, {"status": "ok", "message": self.private_value}),
            (200, self.private_value),
        ):
            with self.subTest(status=status, shape=type(result).__name__):
                response = MagicMock(status=status)
                response.__aenter__.return_value = response
                response.json = AsyncMock(return_value=result)
                session = MagicMock()
                session.post.return_value = response
                with self.assertRaises(RuntimeError) as raised:
                    await rt._flaresolverr_request(
                        session, self.cfg, "https://tracker.invalid/forum/login.php"
                    )
                self.assertEqual(
                    str(raised.exception),
                    f"FlareSolverr request failed (HTTP {status})",
                )
                self.assertNotIn(self.private_value, str(raised.exception))

    async def test_malformed_solution_is_rejected_without_echoing_it(self) -> None:
        response = MagicMock(status=200)
        response.__aenter__.return_value = response
        response.json = AsyncMock(
            return_value={"status": "ok", "solution": self.private_value}
        )
        session = MagicMock()
        session.post.return_value = response
        with self.assertRaises(TypeError) as raised:
            await rt._flaresolverr_request(
                session, self.cfg, "https://tracker.invalid/forum/login.php"
            )
        self.assertEqual(
            str(raised.exception), "FlareSolverr returned an invalid solution"
        )
        self.assertNotIn(self.private_value, str(raised.exception))


class GetContractTests(unittest.IsolatedAsyncioTestCase):
    """Reject failed or malformed target pages at the existing GET boundary."""

    def setUp(self) -> None:
        self.cfg = {
            rt.CONF_FLARESOLVERR_URL: "http://solver.invalid/v1",
        }
        self.url = "https://tracker.invalid/forum/index.php"
        self.session = MagicMock()
        self.private_value = secrets.token_urlsafe(16)

    async def get_solution(self, solution: dict[str, Any]) -> str:
        # Exercise only the existing successful-HTTP branch; no real site is called.
        with (
            patch.object(
                rt,
                "_http_get_text_direct",
                autospec=True,
                return_value="<p>cf-browser-verification</p>",
            ),
            patch.object(
                rt, "_flaresolverr_request", AsyncMock(return_value=solution)
            ) as request,
        ):
            try:
                return await rt._http_get_text(self.session, self.cfg, self.url)
            finally:
                request.assert_awaited_once()

    async def test_direct_failures_never_try_an_alternative_route(self) -> None:
        failures = [
            rt.TrackerAccessError("blocked", "Fixture HTTP 403"),
            rt.TrackerAccessError("rate_limited", "Fixture HTTP 429"),
            rt.TrackerAccessError("requires_user_verification", "Fixture challenge"),
            RuntimeError("HTTP 503"),
            RuntimeError("HTTP 503\x08"),
        ]
        for error in failures:
            with self.subTest(error=str(error)):
                with (
                    patch.object(
                        rt, "_http_get_text_direct", autospec=True, side_effect=error
                    ),
                    patch.object(
                        rt,
                        "_flaresolverr_request",
                        AsyncMock(
                            return_value={"status": 200, "response": "Unexpected page"}
                        ),
                    ) as alternative,
                    self.assertRaises(RuntimeError) as raised,
                ):
                    await rt._http_get_text(self.session, self.cfg, self.url)
                self.assertIs(raised.exception, error)
                alternative.assert_not_awaited()

    async def test_normal_direct_page_is_returned_without_alternative(self) -> None:
        page = "<p>Normal catalog content</p>"
        with (
            patch.object(rt, "_http_get_text_direct", autospec=True, return_value=page),
            patch.object(rt, "_flaresolverr_request", AsyncMock()) as alternative,
        ):
            self.assertEqual(
                await rt._http_get_text(self.session, self.cfg, self.url), page
            )
        alternative.assert_not_awaited()

    async def test_target_http_failures_are_not_successful_pages(self) -> None:
        for status in (100, 199, 300, 301, 401, 403, 429, 500, 503):
            with self.subTest(status=status):
                with self.assertRaises(rt.TrackerAccessError) as raised:
                    await self.get_solution(
                        {"status": status, "response": self.private_value}
                    )
                self.assertNotIn(self.private_value, str(raised.exception))
                if status == 403:
                    self.assertEqual(raised.exception.access_status, "blocked")
                elif status == 429:
                    self.assertEqual(raised.exception.access_status, "rate_limited")
                elif status == 401:
                    self.assertEqual(raised.exception.access_status, "expired")

    async def test_malformed_target_status_is_rejected(self) -> None:
        for status in (None, True, "200", 200.5, {}, []):
            with self.subTest(status=status), self.assertRaises(rt.TrackerAccessError):
                await self.get_solution({"status": status, "response": "<p>Page</p>"})

    async def test_missing_nontext_or_empty_target_page_is_rejected(self) -> None:
        for value in (None, True, 1, {}, [], b"text", "", "   "):
            with self.subTest(value=value), self.assertRaises(rt.TrackerAccessError):
                await self.get_solution({"status": 200, "response": value})
        with self.assertRaises(rt.TrackerAccessError):
            await self.get_solution({"status": 200})

    async def test_target_challenge_and_expired_session_remain_failures(self) -> None:
        cases = (
            (
                (
                    "<title>Just a moment...</title>"
                    '<script src="/cdn-cgi/challenge-platform/"></script>'
                ),
                {},
                "requires_user_verification",
            ),
            (
                "<p>Page</p>",
                {"cf-mitigated": "challenge"},
                "requires_user_verification",
            ),
            (LOGIN_FORM, {}, "expired"),
        )
        for page, headers, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(rt.TrackerAccessError) as raised:
                    await self.get_solution(
                        {"status": 200, "response": page, "headers": headers}
                    )
                self.assertEqual(raised.exception.access_status, expected)

    async def test_malformed_target_headers_are_rejected(self) -> None:
        for headers in ("headers", [], {"cf-mitigated": []}, {1: "value"}):
            with (
                self.subTest(headers=headers),
                self.assertRaises(rt.TrackerAccessError),
            ):
                await self.get_solution(
                    {"status": 200, "response": "<p>Page</p>", "headers": headers}
                )

    async def test_valid_target_html_is_returned(self) -> None:
        page = "<p>Catalog content</p>"
        for status in (200, 201, 206):
            with self.subTest(status=status):
                self.assertEqual(
                    await self.get_solution({"status": status, "response": page}), page
                )


if __name__ == "__main__":
    unittest.main()
