"""Regression tests for the media session status contract."""
import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[1] / "custom_components/rutracker_transmission/auth_state.py"
spec = importlib.util.spec_from_file_location("auth_state", path)
auth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auth)


class SessionStatusTest(unittest.TestCase):
    def test_blocked(self):
        self.assertEqual(auth.classify_session(403)[0], "blocked")

    def test_access_challenge_is_not_an_invalid_password(self):
        self.assertEqual(auth.classify_session(403, '<title>Just a moment...</title><script src="/cdn-cgi/challenge-platform/"></script>')[0], "requires_user_verification")

    def test_expired(self):
        self.assertEqual(auth.classify_session(401)[0], "expired")
        self.assertEqual(auth.classify_session(200, '<input name="login_username"><input name="login_password">')[0], "expired")

    def test_authenticated_requires_evidence(self):
        self.assertEqual(auth.classify_session(200, '<a href="login.php?logout=1">Exit</a>')[0], "authenticated")
        self.assertEqual(auth.classify_session(200, "hello")[0], "unverified")

    def test_network(self):
        self.assertEqual(auth.classify_session(None)[0], "network_error")

    def test_zero_results_not_misleading(self):
        self.assertEqual(auth.search_failure(["HTTP 403", "HTTP 403"], True, 0)[0], "error")
        self.assertEqual(auth.search_failure([], False, 0)[0], "error")
        self.assertEqual(auth.search_failure([], True, 0)[0], "done")


if __name__ == "__main__":
    unittest.main()
