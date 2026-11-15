"""Scenario preparation cannot turn known authorization refusal into uncertainty."""

# Preserve nonpackage stdlib unittest discovery and its real assertions.
# ruff: noqa: PT009, PT027, INP001
import copy
import json
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

fixture = SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_kodi_alice_provision.py")))
)


class NativeWrapperRefusalError(RuntimeError):
    """Model the pinned native wrapper's non-success exception boundary."""


class NativeResponseCheckingSession(fixture.NativeRequestSession):
    """Consume a non-200 response before the caller can inspect it, as native does."""

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        """Exercise response handling after the real guarded transport callback."""
        response = await super().request(method, url, **kwargs)
        if response.status != 200:
            message = "native_wrapper_rejected_response"
            raise NativeWrapperRefusalError(message)
        return response


class AliceDispatchBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """Run the production provisioner and guarded session against a strict fake cloud."""

    setUp = fixture.AliceProvisionTests.setUp
    runner = fixture.AliceProvisionTests.runner

    def native_runner(self) -> tuple[Any, Any]:
        """Keep the wrapper response check outside the owned dispatch interceptor."""
        runner = self.runner()
        transport = fixture.NativeRequestTransport(self.api, self.journal)
        native = self.module.guard_native_session_class(NativeResponseCheckingSession)(
            transport
        )
        api = self.module.NativeYandexAPI(native, lambda *_args, **_kwargs: None)
        api.devices = self.api.devices
        api.scenarios = self.api.scenarios
        runner.api = api
        return runner, transport

    async def _authorization_refusal(self, status: int) -> None:
        runner, transport = self.native_runner()
        transport.reject_status = status
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^scenario_create_rejected$"
        ):
            await runner.run(apply=True)
        operation = json.loads(self.journal.read_text())["operations"][fixture.PHRASE]
        self.assertEqual(operation["status"], "rejected")
        self.assertEqual(operation["http_status"], status)
        self.assertEqual(transport.released_statuses, [status])
        self.assertEqual(self.api.attempts, 1)
        retry, _retry_transport = self.native_runner()
        result = await retry.run(apply=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.api.attempts, 3)
        await retry.run(apply=True)
        self.assertEqual(self.api.attempts, 3)

    async def test_unauthorized_is_classified_before_native_consumption(self) -> None:
        """A 401 cannot create a scenario and remains explicitly retryable after repair."""
        await self._authorization_refusal(401)

    async def test_forbidden_is_classified_before_native_consumption(self) -> None:
        """A 403 receives the same known-no-write treatment without a hidden replay."""
        await self._authorization_refusal(403)

    async def test_unknown_failure_remains_pending_without_repost(self) -> None:
        """A server failure still has an uncertain write outcome."""
        runner, transport = self.native_runner()
        transport.reject_status = 500
        with self.assertRaisesRegex(self.module.ProvisionError, "^write_pending$"):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(
            json.loads(self.journal.read_text())["operations"][fixture.PHRASE][
                "status"
            ],
            "pending",
        )
        retry, _transport = self.native_runner()
        with self.assertRaisesRegex(self.module.ProvisionError, "^write_pending$"):
            await retry.run(apply=True)
        self.assertEqual(self.api.attempts, 1)

    def add_owner_during_context(
        self, runner: Any, *, call: int, device: str = "movie-device"
    ) -> dict[str, Any]:
        """Place an owner write at an explicit await boundary without issuing a request."""
        owner = dict(
            self.module.scenario_payload(fixture.PHRASE, device),
            id="owner-movie",
            is_active=True,
        )
        calls = 0

        async def context() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == call:
                self.api.rows["owner-movie"] = copy.deepcopy(owner)
            return copy.deepcopy(self.current_binding)

        runner.context_check = context
        return owner

    async def test_owner_created_before_dispatch_read_is_reused(self) -> None:
        """A known exact owner scenario suppresses our stale planned creation."""
        runner, _transport = self.native_runner()
        owner = self.add_owner_during_context(runner, call=2)
        result = await runner.run(apply=True)
        self.assertEqual(result["scenarios"][fixture.PHRASE], "owner-movie")
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(self.api.rows["owner-movie"], owner)
        journal = json.loads(self.journal.read_text())
        self.assertNotIn(fixture.PHRASE, journal["operations"])
        self.assertIn("owner-movie", journal["preexisting"])

    async def test_owner_conflict_before_dispatch_has_no_pending_intent(self) -> None:
        """An observed incompatible owner definition blocks before transport."""
        runner, transport = self.native_runner()
        owner = self.add_owner_during_context(
            runner, call=2, device="owner-other-device"
        )
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^scenario_conflict:definition$"
        ):
            await runner.run(apply=True)
        self.assertEqual(self.api.attempts, 0)
        self.assertEqual(transport.pending_at_dispatch, [])
        self.assertEqual(json.loads(self.journal.read_text())["operations"], {})
        self.assertEqual(self.api.rows["owner-movie"], owner)

    async def test_last_window_owner_conflict_is_recorded_without_repost(self) -> None:
        """Independent HA and cloud APIs cannot atomically exclude a later owner write."""
        runner, _transport = self.native_runner()
        owner = self.add_owner_during_context(runner, call=3)
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^scenario_conflict:duplicate_phrase$"
        ):
            await runner.run(apply=True)
        operation = json.loads(self.journal.read_text())["operations"][fixture.PHRASE]
        self.assertEqual(operation["status"], "conflict")
        self.assertEqual(operation["error"], "scenario_conflict:duplicate_phrase")
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(self.api.rows["owner-movie"], owner)
        retry, _retry_transport = self.native_runner()
        with self.assertRaisesRegex(
            self.module.ProvisionError, "^scenario_conflict:duplicate_phrase$"
        ):
            await retry.run(apply=True)
        self.assertEqual(self.api.attempts, 1)
        self.assertEqual(self.api.rows["owner-movie"], owner)


if __name__ == "__main__":
    unittest.main()
