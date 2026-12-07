"""Exercise the real search pipeline with a controlled HTTP boundary."""

from __future__ import annotations

import ast
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components/rutracker_transmission"


def _offline_node_allowed(node: ast.AST) -> bool:
    """Keep the same trusted source while excluding HA imports and validation schemas."""
    if isinstance(node, ast.ImportFrom):
        return not (node.level or (node.module or "").startswith("homeassistant"))
    if isinstance(node, ast.Import):
        return all(alias.name != "voluptuous" for alias in node.names)
    if isinstance(node, ast.Assign):
        return not any(
            isinstance(target, ast.Name) and target.id.endswith("_SCHEMA")
            for target in node.targets
        )
    return True


def load_search_code() -> Any:
    module = ModuleType("search_pipeline_under_test")
    sys.modules[module.__name__] = module
    namespace = module.__dict__
    namespace.update(CONF_HOST="host", CONF_PORT="port", CONF_PATH="path")
    for name in ("auth_state", "const", "credentials"):
        spec = importlib.util.spec_from_file_location(
            "search_test_" + name, COMPONENT / (name + ".py")
        )
        imported = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = imported
        spec.loader.exec_module(imported)
        namespace.update(
            {
                key: value
                for key, value in vars(imported).items()
                if not key.startswith("__")
            }
        )
    for filename in ("catalog.py", "__init__.py"):
        tree = ast.parse((COMPONENT / filename).read_text())
        selected = [node for node in tree.body if _offline_node_allowed(node)]
        exec(  # noqa: S102  # Execute only trusted AST extracted from versioned source under test.
            compile(
                ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])),
                str(COMPONENT / filename),
                "exec",
            ),
            namespace,
        )
    return module


class HTTPResponse:
    """Provide the h t t p response test fixture."""

    def __init__(self, status, body) -> None:
        self.status, self.body = status, body.encode()
        self.headers = {"Content-Type": "text/html; charset=utf-8"}

    async def __aenter__(self) -> Any:
        """Return the simulated HTTP response."""
        return self

    async def __aexit__(self, *args: object) -> None:
        """Complete the simulated response context."""

    async def read(self) -> Any:
        return self.body


class HTTPBoundary:
    """Provide the h t t p boundary test fixture."""

    def __init__(self, status, body) -> None:
        self.status, self.body, self.urls = status, body, []

    def get(self, url, **kwargs: Any) -> Any:
        self.urls.append(url)
        return HTTPResponse(self.status, self.body)


class SearchFailureTests(unittest.IsolatedAsyncioTestCase):
    """Verify search failure behavior."""

    async def run_search(self, status, body) -> Any:
        module = load_search_code()
        boundary = HTTPBoundary(status, body)
        module.async_get_clientsession = lambda _hass: boundary
        module.async_dispatcher_send = lambda *_args: None
        with tempfile.TemporaryDirectory(prefix="media-search-test-") as directory:
            cookies = Path(directory) / "cookies"
            cookies.write_text("test-session=fixture")
            cfg = {
                "cookies_file": str(cookies),
                "rutracker_url": "https://tracker.invalid/forum",
                "feed_url": "https://feed.invalid/{forum_id}",
            }

            async def executor(function, *args: Any) -> Any:
                return function(*args)

            hass = SimpleNamespace(
                data={"rutracker_transmission": {"config": cfg}},
                async_add_executor_job=executor,
            )
            call = SimpleNamespace(
                data={
                    "query": "Example Series",
                    "media_type": "series",
                    "max_results": 8,
                    "verify_mode": "none",
                    "min_seeders": 0,
                }
            )
            result = await module._handle_search(hass, call)
        return result, boundary.urls

    async def test_access_challenge_stops_after_one_request(self) -> None:
        result, urls = await self.run_search(
            403,
            '<title>Just a moment...</title><script src="/cdn-cgi/challenge-platform/"></script>',
        )
        self.assertEqual(len(urls), 1)
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["requires_user_verification"])
        self.assertNotIn("Found 0", result["message"])

    async def test_login_form_stops_search_and_does_not_try_public_feeds(self) -> None:
        result, urls = await self.run_search(
            200, '<input name="login_username"><input name="login_password">'
        )
        self.assertEqual(len(urls), 1)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["access_status"], "expired")


if __name__ == "__main__":
    unittest.main()
