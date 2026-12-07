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
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant import auth
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockUser

from custom_components import rutracker_transmission as integration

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

    def test_oversized_serialized_credentials_preserve_the_existing_pair(self) -> None:
        self.store.resolve("ultra", "old-password")
        before = self.path.read_bytes()
        for username, value in (
            ("ultra", "x" * 16384),
            ("x" * 16384, "replacement"),
            ("ultra", "é" * 3000),
        ):
            with self.subTest(username_length=len(username), value_length=len(value)):
                with patch("os.replace") as replace_file, self.assertRaises(ValueError):
                    self.store.resolve(username, value)
                replace_file.assert_not_called()
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(self.store.load().password, "old-password")
                self.assertEqual(
                    sorted(path.name for path in self.path.parent.iterdir()),
                    [self.path.name],
                )

    def test_exact_serialized_byte_limit_remains_readable(self) -> None:
        original = self.store.resolve("ultra", "old")
        overhead = len(self.path.read_bytes()) - len(original.password)
        bounded = replace(original, password="x" * (16384 - overhead))
        self.store._save(bounded)
        self.assertEqual(self.path.stat().st_size, 16384)
        self.assertEqual(self.store.load(), bounded)
        with self.assertRaises(ValueError):
            self.store._save(replace(bounded, password=bounded.password + "x"))
        self.assertEqual(self.store.load(), bounded)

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
                "CONF_FLARESOLVERR_URL": "flaresolverr_url",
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

        with tempfile.TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            try:
                with (
                    patch.object(integration, "_handle_login", side_effect=login),
                    patch.object(integration, "_session_status", side_effect=status),
                    patch.object(
                        integration.discovery, "async_load_platform", AsyncMock()
                    ),
                ):
                    await integration.async_setup(hass, {integration.DOMAIN: {}})
                    result = await hass.services.async_call(
                        integration.DOMAIN,
                        "login",
                        {"method": "http"},
                        blocking=True,
                        return_response=True,
                        context=Context(),
                    )
            finally:
                await hass.async_stop()
        self.assertEqual(calls, [False])
        self.assertFalse(result["ok"])
        self.assertFalse(result["login_ok"])
        self.assertNotIn("Вход подтверждён", result["login_message"])


class CredentialServiceTests(unittest.IsolatedAsyncioTestCase):
    """Enforce HA administrator access at the registered credential services."""

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="credential-services-")
        self.addCleanup(self.temp.cleanup)
        self.hass = HomeAssistant(self.temp.name)
        self.addAsyncCleanup(self.hass.async_stop)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        dr.async_setup(self.hass)
        await dr.async_load(self.hass, load_empty=True)
        self.hass.auth = await auth.auth_manager_from_config(self.hass, [], [])
        self.reader = MockUser(name="Read-only fixture").add_to_hass(self.hass)
        self.admin = MockUser(name="Administrator fixture", is_owner=True).add_to_hass(
            self.hass
        )
        self.path = Path(self.temp.name) / "credentials.json"
        self.env_path = Path(self.temp.name) / "fixture.env"
        self.cookie_path = Path(self.temp.name) / "cookies"
        self.cookie_path.write_text("fixture-session=value")
        self.store = integration.CredentialStore(self.path)
        self.store.resolve("fixture", "original-password")
        config = {
            integration.CONF_CREDENTIALS_FILE: str(self.path),
            integration.CONF_ENV_FILE: str(self.env_path),
            integration.CONF_COOKIES_FILE: str(self.cookie_path),
        }
        with patch.object(integration.discovery, "async_load_platform", AsyncMock()):
            await integration.async_setup(self.hass, {integration.DOMAIN: config})

    async def call_service(self, name, data, user) -> Any:
        return await self.hass.services.async_call(
            integration.DOMAIN,
            name,
            data,
            context=Context(user_id=user.id),
            blocking=True,
            return_response=True,
        )

    async def test_non_admin_cannot_change_credentials_or_login(self) -> None:
        original = self.path.read_bytes()
        cookies = self.cookie_path.read_bytes()
        with (
            patch.object(integration, "_login_http", AsyncMock()) as network,
            patch.object(
                integration, "_login_with_host_browser", AsyncMock()
            ) as browser,
        ):
            for name, data in (
                (
                    "save_credentials",
                    {"username": "changed", "password": "replacement"},
                ),
                ("forget_password", {}),
                ("login", {"username": "changed", "password": "replacement"}),
            ):
                with self.subTest(service=name), self.assertRaises(Unauthorized):
                    await self.call_service(name, data, self.reader)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(self.cookie_path.read_bytes(), cookies)
            network.assert_not_awaited()
            browser.assert_not_awaited()

    async def test_implicit_environment_save_also_requires_admin(self) -> None:
        self.store.forget()
        self.env_path.write_text(
            "RUTRACKER_USERNAME=fixture\nRUTRACKER_PASSWORD=environment-password\n"
        )
        with patch.object(
            integration,
            "_login_http",
            AsyncMock(return_value={"ok": False, "error": "fixture rejection"}),
        ) as network:
            with self.assertRaises(Unauthorized):
                await self.call_service("login", {}, self.reader)
            self.assertFalse(self.path.exists())
            network.assert_not_awaited()
            result = await self.call_service("login", {}, self.admin)
        self.assertFalse(result["login_ok"])
        self.assertTrue(result["password_save_ok"])
        self.assertEqual(self.store.load().password, "environment-password")
        network.assert_awaited_once()

    async def test_admin_can_save_login_and_forget_without_touching_cookies(
        self,
    ) -> None:
        cookies = self.cookie_path.read_bytes()
        with patch.object(
            integration,
            "_login_http",
            AsyncMock(return_value={"ok": False, "error": "fixture rejection"}),
        ) as network:
            result = await self.call_service(
                "save_credentials",
                {"username": "fixture", "password": "saved-password"},
                self.admin,
            )
            self.assertTrue(result["password_save_ok"])
            self.assertEqual(self.store.load().password, "saved-password")
            network.assert_not_awaited()
            result = await self.call_service(
                "login",
                {"username": "fixture", "password": "login-password", "method": "http"},
                self.admin,
            )
            self.assertTrue(result["password_save_ok"])
            self.assertFalse(result["login_ok"])
            self.assertEqual(self.store.load().password, "login-password")
            network.assert_awaited_once()
            result = await self.call_service("forget_password", {}, self.admin)
        self.assertTrue(result["ok"])
        self.assertFalse(self.path.exists())
        self.assertEqual(self.cookie_path.read_bytes(), cookies)


if __name__ == "__main__":
    unittest.main()
