"""Regression tests for the media session status contract."""

import importlib.util
import unittest
from pathlib import Path

path = (
    Path(__file__).resolve().parents[1]
    / "custom_components/rutracker_transmission/auth_state.py"
)
spec = importlib.util.spec_from_file_location("auth_state", path)
auth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auth)


class SessionStatusTest(unittest.TestCase):
    """Provide the session status test test fixture."""

    def test_blocked(self) -> None:
        self.assertEqual(auth.classify_session(403)[0], "blocked")

    def test_access_challenge_is_not_an_invalid_password(self) -> None:
        self.assertEqual(
            auth.classify_session(
                403,
                '<title>Just a moment...</title><script src="/cdn-cgi/challenge-platform/"></script>',
            )[0],
            "requires_user_verification",
        )

    def test_expired(self) -> None:
        self.assertEqual(auth.classify_session(401)[0], "expired")
        self.assertEqual(
            auth.classify_session(
                200, '<input name="login_username"><input name="login_password">'
            )[0],
            "expired",
        )

    def test_authenticated_requires_evidence(self) -> None:
        self.assertEqual(
            auth.classify_session(200, '<a href="login.php?logout=1">Exit</a>')[0],
            "authenticated",
        )
        self.assertEqual(auth.classify_session(200, "hello")[0], "unverified")

    def test_network(self) -> None:
        self.assertEqual(auth.classify_session(None)[0], "network_error")

    def test_zero_results_not_misleading(self) -> None:
        self.assertEqual(
            auth.search_failure(
                ["HTTP 403", "HTTP 403"], has_cookie=True, result_count=0
            )[0],
            "error",
        )
        self.assertEqual(
            auth.search_failure([], has_cookie=False, result_count=0)[0], "error"
        )
        self.assertEqual(
            auth.search_failure([], has_cookie=True, result_count=0)[0], "done"
        )


if __name__ == "__main__":
    unittest.main()
