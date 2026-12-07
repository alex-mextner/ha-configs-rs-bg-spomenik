"""Credential persistence never depends on the tracker accepting a login."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

SOURCE = (
    Path(__file__).resolve().parents[1]
    / "custom_components/rutracker_transmission/credentials.py"
)


def load_store() -> Any:
    spec = importlib.util.spec_from_file_location("rutracker_credentials", SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.CredentialStore


class CredentialStoreTests(unittest.TestCase):
    """Verify credential store behavior."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="media-credentials-test-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "credentials.json"
        self.store = load_store()(self.path)

    def test_save_is_private_and_status_never_returns_password(self) -> None:
        credentials = self.store.resolve("ultra", "test-password")
        self.assertEqual(credentials.username, "ultra")
        self.assertEqual(credentials.password, "test-password")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        status = self.store.status()
        self.assertTrue(status["password_saved"])
        self.assertTrue(status["password_saved_at"])
        self.assertNotIn("test-password", json.dumps(status))
        self.assertNotIn("test-password", repr(credentials))

    def test_blank_fields_reuse_saved_credentials_after_new_instance(self) -> None:
        self.store.resolve("ultra", "test-password")
        reopened = load_store()(self.path)
        credentials = reopened.resolve("", "")
        self.assertEqual(
            (credentials.username, credentials.password), ("ultra", "test-password")
        )
        before = self.path.read_bytes()
        reopened.resolve("ultra", "")
        self.assertEqual(self.path.read_bytes(), before)

    def test_different_username_cannot_reuse_another_accounts_password(self) -> None:
        self.store.resolve("ultra", "test-password")
        with self.assertRaises(ValueError):
            self.store.resolve("someone-else", "")
        self.assertEqual(self.store.resolve("", "").username, "ultra")

    def test_failed_atomic_replacement_keeps_existing_credentials(self) -> None:
        self.store.resolve("ultra", "old-password")
        before = self.path.read_bytes()
        with (
            patch("os.replace", side_effect=OSError("disk unavailable")),
            self.assertRaises(OSError),
        ):
            self.store.resolve("ultra", "new-password")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(
            sorted(p.name for p in self.path.parent.iterdir()), [self.path.name]
        )

    def test_explicit_forget_removes_password_only(self) -> None:
        self.store.resolve("ultra", "test-password")
        sibling = self.path.with_name("cookies")
        sibling.write_text("test-session")
        self.store.forget()
        self.assertFalse(self.store.status()["password_saved"])
        self.assertEqual(sibling.read_text(), "test-session")

    def test_environment_fallback_is_saved_for_reuse(self) -> None:
        credentials = self.store.resolve(
            "",
            "",
            {
                "RUTRACKER_USERNAME": "ultra",
                "RUTRACKER_PASSWORD": "environment-password",
            },
        )
        self.assertEqual(credentials.password, "environment-password")
        self.assertTrue(self.store.status()["password_saved"])

    def test_changed_username_does_not_borrow_environment_password(self) -> None:
        with self.assertRaises(ValueError):
            self.store.resolve(
                "someone-else",
                "",
                {
                    "RUTRACKER_USERNAME": "ultra",
                    "RUTRACKER_PASSWORD": "environment-password",
                },
            )
        self.assertFalse(self.path.exists())

    def test_atomic_save_syncs_both_file_and_parent_directory(self) -> None:
        synced = []
        original = os.fsync

        def record(fd) -> Any:
            synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            return original(fd)

        with patch("os.fsync", side_effect=record):
            self.store.resolve("ultra", "test-password")
        self.assertEqual(synced, [False, True])

    def test_corrupt_store_does_not_leak_its_contents_in_error(self) -> None:
        self.path.write_text('{"password":"hidden-value",')
        with self.assertRaises(ValueError) as caught:
            self.store.resolve("", "")
        self.assertNotIn("hidden-value", str(caught.exception))


class LoginPersistenceTests(unittest.IsolatedAsyncioTestCase):
    """Verify login persistence behavior."""

    async def test_failed_login_keeps_password_and_blank_login_reuses_it(self) -> None:
        with tempfile.TemporaryDirectory(prefix="media-login-test-") as directory:
            store = load_store()(Path(directory) / "credentials.json")
            cfg = {
                "credentials_file": str(store.path),
                "env_file": str(Path(directory) / "missing.env"),
            }
            received = []
            stored_at_network_call = []

            async def login_http(_config, username, password) -> Any:
                received.append((username, password))
                stored_at_network_call.append(store.path.exists())
                return {
                    "ok": False,
                    "method": "http",
                    "error": "login page HTTP 403",
                    "requires_user_verification": True,
                }

            async def login_browser(*_args: Any) -> None:
                msg = "A denied HTTP login must not switch access methods"
                raise AssertionError(msg)

            async def executor(function, *args: Any) -> Any:
                return function(*args)

            namespace = {
                "__name__": "login_under_test",
                "Any": object,
                "CredentialStore": load_store(),
                "Path": Path,
                "DOMAIN": "rutracker_transmission",
                "CONF_ENV_FILE": "env_file",
                "CONF_CREDENTIALS_FILE": "credentials_file",
                "DEFAULT_CREDENTIALS_FILE": str(store.path),
                "CONF_COOKIES_FILE": "cookies_file",
                "DEFAULT_COOKIES_FILE": str(Path(directory) / "cookies"),
                "_login_http": login_http,
                "_login_with_host_browser": login_browser,
            }
            tree = ast.parse((SOURCE.parent / "__init__.py").read_text())
            names = {
                "_handle_login",
                "_save_credentials",
                "_resolve_login_credentials",
                "_attempt_login",
                "_read_env_values",
                "_credential_store",
                "_sanitize_login_attempt",
                "_store_login_cookies",
            }
            selected = [
                ast.ImportFrom(
                    module="__future__", names=[ast.alias(name="annotations")], level=0
                )
            ]
            selected.extend(
                node
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in names
            )
            exec(  # noqa: S102  # Execute only trusted AST extracted from versioned source under test.
                compile(
                    ast.fix_missing_locations(
                        ast.Module(body=selected, type_ignores=[])
                    ),
                    str(SOURCE.parent / "__init__.py"),
                    "exec",
                ),
                namespace,
            )
            hass = SimpleNamespace(
                data={"rutracker_transmission": {"config": cfg}},
                async_add_executor_job=executor,
            )
            first = await namespace["_handle_login"](
                hass,
                SimpleNamespace(
                    data={
                        "username": "ultra",
                        "password": "test-password",
                        "method": "auto",
                    }
                ),
            )
            second = await namespace["_handle_login"](
                hass,
                SimpleNamespace(
                    data={"username": "", "password": "", "method": "auto"}
                ),
            )
            self.assertEqual(stored_at_network_call, [True, True])
            self.assertEqual(
                received, [("ultra", "test-password"), ("ultra", "test-password")]
            )
            self.assertTrue(first["password_saved"])
            self.assertTrue(first["password_save_ok"])
            self.assertTrue(second["password_saved"])
            self.assertEqual(len(first["attempts"]), 1)
            self.assertTrue(first["requires_user_verification"])
            self.assertNotIn("test-password", json.dumps(first))
            saved_only = await namespace["_save_credentials"](
                hass,
                SimpleNamespace(
                    data={"username": "ultra", "password": "replacement-password"}
                ),
            )
            self.assertTrue(saved_only["password_save_ok"])
            self.assertEqual(
                len(received), 2, "Saving credentials must not contact the tracker"
            )
            self.assertEqual(store.resolve("", "").password, "replacement-password")
            self.assertNotIn("replacement-password", json.dumps(saved_only))

    async def test_failed_login_never_probes_a_second_route_or_confirms_old_session(
        self,
    ) -> None:
        calls = []
        handlers = {}

        async def login(_hass, _call) -> Any:
            return {
                "ok": False,
                "password_save_ok": True,
                "password_saved": True,
                "status": "requires_user_verification",
                "requires_user_verification": True,
                "error": "Access challenge",
                "method": "http",
            }

        async def status(_hass, *, check_remote=True) -> Any:
            calls.append(check_remote)
            return {
                "ok": check_remote,
                "status": "authenticated" if check_remote else "unverified",
                "message": "old session",
                "password_saved": True,
                "cookie_saved": True,
            }

        async def load_platform(*args: Any) -> None:
            pass

        namespace = {
            "__name__": "adapter_under_test",
            "DOMAIN": "rutracker_transmission",
            "_handle_login": login,
            "_session_status": status,
            "discovery": SimpleNamespace(async_load_platform=load_platform),
            "SupportsResponse": SimpleNamespace(ONLY=1),
            "SERVICE_SEARCH": "search",
            "SERVICE_ADD": "add",
            "SERVICE_LOGIN": "login",
            "SEARCH_SCHEMA": {},
            "ADD_SCHEMA": {},
            "LOGIN_SCHEMA": {},
            "STATUS_SCHEMA": {},
            "TORRENT_SCHEMA": {},
            "FILE_SELECTION_SCHEMA": {},
            "RESULT_SELECTION_SCHEMA": {},
            "vol": SimpleNamespace(Schema=lambda value: value),
        }
        tree = ast.parse((SOURCE.parent / "__init__.py").read_text())
        setup = next(
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup"
        )
        selected = [
            ast.ImportFrom(
                module="__future__", names=[ast.alias(name="annotations")], level=0
            ),
            setup,
        ]
        exec(  # noqa: S102  # Execute only trusted AST extracted from versioned source under test.
            compile(
                ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])),
                "adapter_under_test",
                "exec",
            ),
            namespace,
        )

        def register(_domain, name, handler, **_kwargs: Any) -> None:
            handlers[name] = handler

        hass = SimpleNamespace(
            data={}, services=SimpleNamespace(async_register=register)
        )
        await namespace["async_setup"](hass, {"rutracker_transmission": {}})
        result = await handlers["login"](SimpleNamespace(data={"method": "http"}))
        self.assertEqual(calls, [False])
        self.assertFalse(result["ok"])
        self.assertFalse(result["login_ok"])
        self.assertNotIn("Вход подтверждён", result["login_message"])


if __name__ == "__main__":
    unittest.main()
