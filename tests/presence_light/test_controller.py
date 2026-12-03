"""Asynchronous ordering tests; run the full suite only in CI."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from custom_components.presence_light.controller import (
    Controller,
    ControllerStoppedError,
)
from custom_components.presence_light.policy import Config, Policy


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    """Exercise serialized transport and persistence ordering."""

    async def asyncSetUp(self) -> None:
        self.now = 0
        self.sent = []
        self.saved = []
        self.gate = None
        self.started = asyncio.Event()
        self.fail_storage = False
        self.storage_attempts = 0
        self.fail_transport = False

        async def send(command) -> None:
            self.sent.append(command)
            self.started.set()
            if self.fail_transport:
                message = "simulated transport unavailable"
                raise OSError(message)
            if self.gate is not None:
                gate, self.gate = self.gate, None
                await gate.wait()

        async def save(data) -> None:
            self.storage_attempts += 1
            if self.fail_storage:
                message = "simulated storage unavailable"
                raise OSError(message)
            self.saved.append(data.copy())

        self.controller = Controller(
            Policy(Config()),
            send,
            save,
            lambda: (self.now, 1000 + self.now, 720),
        )
        self.controller.light(on=False, brightness=0)

    async def asyncTearDown(self) -> None:
        await self.controller.close()

    async def test_entry_dispatch(self) -> None:
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0].brightness, 179)

    async def test_brief_absence_keeps_profile_and_recovers_disagreeing_feedback(
        self,
    ) -> None:
        minute = 1198
        self.controller._clock = lambda: (self.now, 1000 + self.now, minute)
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.controller.light(on=True, brightness=179, kelvin=4000)
        await self.controller.flush()
        intent = self.controller.policy.intent_revision
        minute = 1201
        self.now = 180
        self.controller.presence(occupied=False)
        await self.controller.flush()
        self.controller.light(on=False, brightness=0)
        await self.controller.flush()
        self.assertEqual(len(self.sent), 1)
        self.now = 185
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[-1].brightness, 179)
        self.assertEqual(self.sent[-1].kelvin, 4000)
        self.assertEqual(self.controller.policy.intent_revision, intent)

    async def test_manual_off_during_inflight_on_sends_off_next(self) -> None:
        self.gate = gate = asyncio.Event()
        self.controller.presence(occupied=True)
        await asyncio.wait_for(self.started.wait(), 5)
        self.controller.manual_off()
        self.controller.tick()
        gate.set()
        await self.controller.flush()
        self.assertEqual([c.on for c in self.sent], [True, False])
        self.assertTrue(self.saved[-1]["suppressed"])
        self.assertTrue(self.controller.policy.suppressed)

    async def test_repeated_manual_off_refreshes_persisted_deadline(self) -> None:
        self.controller.manual_off()
        await self.controller.flush()
        first = self.saved[-1]["deadline_wall"]
        self.now = 20
        self.controller.manual_off()
        await self.controller.flush()
        self.assertEqual(self.saved[-1]["deadline_wall"], first + 20)

    async def test_queued_final_off_is_dropped_after_reentry(self) -> None:
        self.controller.light(on=True, brightness=100)
        self.controller.presence(occupied=False)
        self.now = 15
        self.controller.tick()
        await self.controller.flush()
        self.now = 1815
        self.controller.tick()
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.assertTrue(all(command.on for command in self.sent))

    async def test_slow_transport_coalesces_fade_steps(self) -> None:
        self.controller.light(on=True, brightness=200)
        self.controller.presence(occupied=False)
        self.now = 15
        self.gate = gate = asyncio.Event()
        self.controller.tick()
        await asyncio.wait_for(self.started.wait(), 5)
        for now in (25, 35, 45, 55, 65):
            self.now = now
            self.controller.tick()
        gate.set()
        await self.controller.flush()
        self.assertEqual(len(self.sent), 2)
        self.assertLess(self.sent[-1].brightness, self.sent[0].brightness)

    async def test_storage_failure_keeps_off_but_blocks_automatic_on(self) -> None:
        self.fail_storage = True
        self.controller.presence(occupied=True)
        self.controller.manual_off()
        await self.controller.flush()
        self.assertFalse(self.sent[-1].on)
        self.assertIsNotNone(self.controller.storage_error)
        self.controller.presence(occupied=False)
        self.now = 15
        self.controller.tick()
        await self.controller.flush()
        self.now = 301
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.assertFalse(self.sent[-1].on)

    async def test_storage_failure_backs_off_and_logs_only_state_changes(self) -> None:
        self.fail_storage = True
        with patch(
            "custom_components.presence_light.controller._LOGGER.exception"
        ) as report:
            self.controller.manual_off()
            await self.controller.flush()
            self.assertEqual(self.storage_attempts, 1)
            for self.now in (1, 2, 10, 29):
                self.controller.tick()
                await self.controller.flush()
            self.assertEqual(self.storage_attempts, 1)
            self.now = 30
            self.controller.tick()
            await self.controller.flush()
            self.assertEqual(self.storage_attempts, 2)
            self.assertEqual(report.call_count, 1)
            self.now = 31
            self.controller.manual_off()
            await self.controller.flush()
            self.assertEqual(self.storage_attempts, 3)
            self.assertEqual(report.call_count, 1)
            self.fail_storage = False
            self.now = 61
            self.controller.tick()
            await self.controller.flush()
            self.assertIsNone(self.controller.storage_error)
            self.assertEqual(self.saved[-1]["deadline_wall"], 1331)

    async def test_close_reports_failure_to_a_waiting_flush(self) -> None:
        self.gate = asyncio.Event()
        self.controller.presence(occupied=True)
        await asyncio.wait_for(self.started.wait(), 5)
        waiter = asyncio.create_task(self.controller.flush())
        await asyncio.sleep(0)
        await self.controller.close()
        with self.assertRaises(ControllerStoppedError):
            await waiter
        self.assertFalse(waiter.cancelled())
        with self.assertRaises(ControllerStoppedError):
            await self.controller.flush()

    async def test_caller_cancellation_does_not_cancel_the_writer(self) -> None:
        self.gate = gate = asyncio.Event()
        self.controller.presence(occupied=True)
        await asyncio.wait_for(self.started.wait(), 5)
        waiter = asyncio.create_task(self.controller.flush())
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertTrue(waiter.cancelled())
        gate.set()
        await self.controller.flush()
        self.assertEqual(len(self.sent), 1)

    async def test_reopen_retains_intent_and_resumes_the_writer(self) -> None:
        self.controller.manual_off()
        await self.controller.flush()
        await self.controller.close()
        self.controller.reopen()
        self.controller.manual_on(40, 2700)
        await self.controller.flush()
        self.assertTrue(self.sent[-1].on)
        self.assertEqual(self.sent[-1].brightness, 40)
        self.assertTrue(self.saved[-1]["manual_hold"])
        self.assertFalse(self.saved[-1]["suppressed"])

    async def test_unavailable_cancels_queue_and_reconciles_latest_off(self) -> None:
        self.controller.light(on=None, brightness=None)
        self.controller.presence(occupied=True)
        self.controller.manual_off()
        await self.controller.flush()
        self.assertEqual(self.sent, [])
        self.controller.light(on=True, brightness=100)
        await self.controller.flush()
        self.assertFalse(self.sent[-1].on)

    async def test_instances_do_not_share_manual_state(self) -> None:
        async def discard(_value) -> None:
            pass

        other = Controller(Policy(Config()), discard, discard, lambda: (0, 1000, 720))
        try:
            other.light(on=False, brightness=0)
            other.presence(occupied=True)
            self.controller.manual_off()
            await asyncio.gather(other.flush(), self.controller.flush())
            self.assertFalse(other.policy.suppressed)
            self.assertTrue(self.controller.policy.suppressed)
        finally:
            await other.close()

    async def test_service_acceptance_without_feedback_keeps_entry_pending(
        self,
    ) -> None:
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.assertTrue(self.controller.policy.entry_pending)
        self.now = 31
        self.controller.tick()
        await self.controller.flush()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(
            self.controller.transport_error, "Actuator did not confirm the last command"
        )
        self.controller.light(on=True, brightness=179, kelvin=4000)
        await self.controller.flush()
        self.assertFalse(self.controller.policy.entry_pending)
        self.assertIsNone(self.controller.transport_error)

    async def test_late_cloud_on_after_off_is_corrected_without_unlocking(self) -> None:
        self.controller.manual_off()
        await self.controller.flush()
        self.controller.light(on=True, brightness=179)
        await self.controller.flush()
        self.assertTrue(self.controller.policy.suppressed)
        self.assertEqual([command.on for command in self.sent], [False, False])

    async def test_immediate_shutdown_persists_unprocessed_manual_off(self) -> None:
        self.controller.manual_off()
        await self.controller.close()
        restored = Policy(Config())
        restored.restore(self.saved[-1], 0, 1000)
        self.assertTrue(restored.suppressed)
        self.assertFalse(restored.original_visit_done)
        self.assertEqual(restored.deadline, 300)

    async def test_temperature_confirmation_is_required(self) -> None:
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.controller.light(on=True, brightness=179, kelvin=2700)
        await self.controller.flush()
        self.assertTrue(self.controller.policy.entry_pending)
        self.controller.light(on=True, brightness=179, kelvin=4000)
        await self.controller.flush()
        self.assertFalse(self.controller.policy.entry_pending)

    async def test_transport_backoff_preserves_urgent_new_manual_off(self) -> None:
        self.fail_transport = True
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.now = 1
        self.controller.tick()
        await self.controller.flush()
        self.assertEqual(len(self.sent), 1)
        self.controller.manual_off()
        await self.controller.flush()
        self.assertEqual([command.on for command in self.sent], [True, False])
        self.now = 2
        self.controller.tick()
        await self.controller.flush()
        self.assertEqual(len(self.sent), 2)
        self.now = 31
        self.controller.tick()
        await self.controller.flush()
        self.assertEqual(len(self.sent), 3)

    async def test_unowned_feedback_reconciles_accepted_entry_after_context_expiry(
        self,
    ) -> None:
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.controller.light(on=True, brightness=179, kelvin=4000)
        await self.controller.flush()
        self.assertFalse(self.controller.policy.entry_pending)
        self.now = 121
        self.controller.light(on=False, brightness=0)
        await self.controller.flush()
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(self.sent[-1].on)
        self.assertEqual(self.sent[-1].brightness, 179)
        self.assertTrue(self.controller.policy.entry_pending)
        self.assertFalse(self.controller.policy.manual_hold)
        self.assertFalse(self.controller.policy.suppressed)

        self.controller.light(on=True, brightness=179, kelvin=4000)
        await self.controller.flush()
        self.controller.presence(occupied=None)
        await self.controller.flush()
        calls = len(self.sent)
        self.controller.light(on=False, brightness=0)
        await self.controller.flush()
        self.assertEqual(len(self.sent), calls)
        self.assertTrue(self.controller.policy.entry_pending)
        self.controller.presence(occupied=True)
        await self.controller.flush()
        self.assertEqual(len(self.sent), calls + 1)
        self.assertTrue(self.sent[-1].on)
        self.assertEqual(self.sent[-1].brightness, 179)
