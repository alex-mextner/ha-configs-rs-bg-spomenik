"""Exercise the real search pipeline with a controlled HTTP boundary."""
from __future__ import annotations
import ast
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components/rutracker_transmission"


def load_search_code():
    module = ModuleType("search_pipeline_under_test")
    sys.modules[module.__name__] = module
    namespace = module.__dict__
    namespace.update(CONF_HOST="host", CONF_PORT="port", CONF_PATH="path")
    for name in ("auth_state", "const", "credentials"):
        spec = importlib.util.spec_from_file_location("search_test_" + name, COMPONENT / (name + ".py"))
        imported = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = imported
        spec.loader.exec_module(imported)
        namespace.update({key: value for key, value in vars(imported).items() if not key.startswith("__")})
    tree = ast.parse((COMPONENT / "__init__.py").read_text())
    selected = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("homeassistant")):
            continue
        if isinstance(node, ast.Import) and any(alias.name == "voluptuous" for alias in node.names):
            continue
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id.endswith("_SCHEMA") for target in node.targets):
            continue
        selected.append(node)
    exec(compile(ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])), str(COMPONENT / "__init__.py"), "exec"), namespace)
    return module


class HTTPResponse:
    def __init__(self, status, body):
        self.status, self.body = status, body.encode()
        self.headers = {"Content-Type": "text/html; charset=utf-8"}
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass
    async def read(self): return self.body


class HTTPBoundary:
    def __init__(self, status, body):
        self.status, self.body, self.urls = status, body, []
    def get(self, url, **kwargs):
        self.urls.append(url)
        return HTTPResponse(self.status, self.body)


class SearchFailureTests(unittest.IsolatedAsyncioTestCase):
    async def run_search(self, status, body):
        module = load_search_code()
        boundary = HTTPBoundary(status, body)
        module.async_get_clientsession = lambda hass: boundary
        module.async_dispatcher_send = lambda *args: None
        with tempfile.TemporaryDirectory(prefix="media-search-test-") as directory:
            cookies = Path(directory) / "cookies"
            cookies.write_text("test-session=fixture")
            cfg = {"cookies_file": str(cookies), "rutracker_url": "https://tracker.invalid/forum", "feed_url": "https://feed.invalid/{forum_id}"}
            async def executor(function, *args): return function(*args)
            hass = SimpleNamespace(data={"rutracker_transmission": {"config": cfg}}, async_add_executor_job=executor)
            call = SimpleNamespace(data={"query": "Example Series", "media_type": "series", "max_results": 8, "verify_mode": "none", "min_seeders": 0})
            result = await module._handle_search(hass, call)
        return result, boundary.urls

    async def test_access_challenge_stops_after_one_request(self):
        result, urls = await self.run_search(403, '<title>Just a moment...</title><script src="/cdn-cgi/challenge-platform/"></script>')
        self.assertEqual(len(urls), 1)
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["requires_user_verification"])
        self.assertNotIn("Found 0", result["message"])

    async def test_login_form_stops_search_and_does_not_try_public_feeds(self):
        result, urls = await self.run_search(200, '<input name="login_username"><input name="login_password">')
        self.assertEqual(len(urls), 1)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["access_status"], "expired")


if __name__ == "__main__": unittest.main()
