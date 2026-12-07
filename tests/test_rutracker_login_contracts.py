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


if __name__ == "__main__":
    unittest.main()
