# Copyright (c) 2026 Alex Mextner
"""Concrete review regressions without household commands or audible playback."""

import asyncio
import hmac
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/host"))
import ha_smart_home_common as common
import ha_smart_home_events as events
import ha_smart_home_recovery as recovery
import ha_smart_home_service as service

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "scripts/music-assistant-reconnect")
)
import ha_recovery_intent as intent


class ConnectionClosedOK(ConnectionError):  # noqa: N818 - exact optional wire exception name is the classifier input.
    """Match the wire classifier without requiring its optional runtime package."""


def player(**changes: object) -> dict:
    """Return one physical speaker's prior active queue."""
    return {
        "id": "studio",
        "provider": "airplay",
        "state": "playing",
        "available": True,
        "enabled": True,
        "queue_id": "studio",
        "item_id": "one",
        **changes,
    }


class IncidentClosureTests(unittest.TestCase):
    """Real user intent and complete inventories terminate obsolete domain work."""

    def setUp(self) -> None:
        self.engine = recovery.Engine({})
        self.sequence = 0
        self.send("snapshot", players=[player()])

    def send(self, kind: str, at: float = 1000, **payload: object) -> list:
        self.sequence += 1
        return self.engine.feed(
            {
                "kind": kind,
                "boot_id": "boot",
                "stream_id": "stream",
                "sequence": self.sequence,
                "observed_at": at,
                **payload,
            },
            at,
        )

    def interrupted(self) -> None:
        self.send("player", player=player(available=False, state="idle"))
        self.engine.due(1005)

    def test_stop_suppresses_effects_but_keeps_an_unavailable_outage_open(
        self,
    ) -> None:
        self.interrupted()
        actions = self.send(
            "intent",
            at=1006,
            command="players/cmd/stop",
            phase="accepted",
            player_ids=["studio"],
            queue_ids=[],
        )
        self.assertEqual(actions, [])
        restored = recovery.Engine(self.engine.state)
        self.assertIsNone(restored.state["incidents"]["player:studio"]["closed"])
        self.assertEqual(self.engine.pending, {})
        self.assertEqual(self.engine.restore, {})

    def test_user_queue_replacement_closes_published_player_work(self) -> None:
        self.interrupted()
        self.engine.players["studio"]["available"] = True
        actions = self.send(
            "queue", at=1006, queue={"id": "studio", "item_id": "new", "state": "idle"}
        )
        self.assertEqual([a["event"]["phase"] for a in actions], ["recovered"])

    def test_runtime_absence_stays_open_until_config_removal_is_proven(self) -> None:
        self.interrupted()
        self.assertEqual(
            self.send("snapshot", at=1006, players=[], inventory_complete=True), []
        )
        actions = self.send(
            "inventory", at=1007, family="players", complete=True, scopes=[]
        )
        self.assertEqual([a["event"]["phase"] for a in actions], ["recovered"])

    def test_explicitly_disabled_player_can_close_its_outage(self) -> None:
        self.interrupted()
        actions = self.send(
            "snapshot", at=1006, players=[player(enabled=False, available=False)]
        )
        self.assertEqual([a["event"]["phase"] for a in actions], ["recovered"])

    def test_pending_play_or_volume_does_not_claim_playback_recovery(self) -> None:
        for command, phase in (
            ("players/cmd/play", "pending"),
            ("players/cmd/volume_set", "accepted"),
            ("ha:volume_set", "observed"),
        ):
            with self.subTest(command=command):
                self.setUp()
                self.interrupted()
                self.engine.players["studio"]["available"] = True
                self.assertEqual(
                    self.send(
                        "intent",
                        at=1006,
                        command=command,
                        phase=phase,
                        player_ids=["studio"],
                        queue_ids=[],
                    ),
                    [],
                )
                self.assertIsNone(
                    self.engine.state["incidents"]["player:studio"]["closed"]
                )

    def test_accepted_stop_closes_available_playback_only_incident(self) -> None:
        self.interrupted()
        self.engine.players["studio"]["available"] = True
        actions = self.send(
            "intent",
            at=1006,
            command="players/cmd/stop",
            phase="accepted",
            player_ids=["studio"],
            queue_ids=[],
        )
        self.assertEqual([a["event"]["phase"] for a in actions], ["recovered"])

    def test_offline_queue_replacement_does_not_close_device_outage(self) -> None:
        self.interrupted()
        self.assertEqual(
            self.send(
                "queue",
                at=1006,
                queue={"id": "studio", "item_id": "new", "state": "paused"},
            ),
            [],
        )

    def test_maintenance_snapshot_cannot_retire_existing_work(self) -> None:
        self.interrupted()
        self.send("maintenance", at=1006, active=True)
        self.assertEqual(
            self.send(
                "snapshot",
                at=1007,
                players=[player(enabled=False)],
                inventory_complete=True,
            ),
            [],
        )
        self.assertIsNone(self.engine.state["incidents"]["player:studio"]["closed"])

    def test_authoritative_missing_scope_closes_but_incomplete_evidence_waits(
        self,
    ) -> None:
        for scope, family in (
            ("provider:removed", "providers"),
            ("ha.integration:removed", "integrations"),
            ("player:studio", "players"),
        ):
            with self.subTest(scope=scope):
                self.setUp()
                self.send(
                    "fault", scope=scope, provider="removed", reason="configuration"
                )
                self.engine.state["subscriber_losses"]["loss"] = {"reconciled": False}
                evidence = {
                    "request_id": "loss",
                    "observed_at": 1006,
                    "boot_id": "boot",
                    "stream_id": "stream",
                    "status": "fresh",
                    "players": [],
                    "faults": [],
                    "inventories": {family: True},
                    "scope_ids": {family: []},
                }
                self.assertEqual(
                    self.engine.reconcile_subscriber_loss(
                        {**evidence, "inventories": {}}, 1006
                    ),
                    [],
                )
                self.assertFalse(
                    self.engine.state["subscriber_losses"]["loss"]["reconciled"]
                )
                actions = self.engine.reconcile_subscriber_loss(evidence, 1006)
                self.assertEqual([a["event"]["phase"] for a in actions], ["recovered"])
                self.assertTrue(
                    self.engine.state["subscriber_losses"]["loss"]["reconciled"]
                )

    def test_announcement_snapshot_cannot_close_known_outage(self) -> None:
        self.interrupted()
        self.assertEqual(
            self.send(
                "snapshot", at=1006, players=[player(announcement=True, item_id="clip")]
            ),
            [],
        )
        incident = self.engine.state["incidents"]["player:studio"]
        self.assertIsNone(
            recovery.incident_broken(
                "player:studio", incident, {}, {"studio": player(announcement=True)}, {}
            )
        )
        self.assertEqual(
            self.send(
                "player",
                at=1007,
                player=player(available=False, state="idle", item_id="one"),
            ),
            [],
        )
        self.assertIsNone(self.engine.state["incidents"]["player:studio"]["closed"])


class SourceBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """Current evidence remains usable across maintenance and socket closure."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state_patch = patch.object(
            events, "LOCAL_STATE", Path(self.temporary.name)
        )
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.source = events.Source({"players": {"studio": {}}})

    def test_completed_stop_survives_collector_restart_only_in_same_boot(self) -> None:
        self.source.record_intent(
            {
                "command": "players/cmd/stop",
                "phase": "accepted",
                "player_ids": ["studio"],
                "queue_ids": [],
            },
            events.time.time(),
        )
        restarted = events.Source({"players": {"studio": {}}})
        self.assertEqual(restarted.stop_intents, self.source.stop_intents)
        path = Path(self.temporary.name) / "intents.json"
        data = json.loads(path.read_text())
        data["boot_id"] = "another-boot"
        path.write_text(json.dumps(data))
        self.assertEqual(events.Source({}).stop_intents, {})

    async def test_runtime_absence_and_bad_foreign_id_do_not_remove_saved_player(
        self,
    ) -> None:
        socket = AsyncMock()

        async def reply(command: str, _args=None) -> list:
            if command == "player_queues/all":
                return []
            if command == "players/all":
                return [
                    {"player_id": "studio", "available": False},
                    {"player_id": "foreign invalid id"},
                ]
            if command == "config/players":
                return [{"player_id": "studio", "enabled": True}]
            return []

        socket.call.side_effect = reply
        _, players = await self.source.read_playback(socket)
        self.assertIn("studio", players)
        self.assertFalse(self.source.playback_complete)
        payload = {"inventories": {}, "scope_ids": {}}
        await self.source.reconcile_ma(payload, socket)
        self.assertEqual(payload["scope_ids"]["players"], ["player:studio"])
        socket.call.assert_any_await(
            "config/players",
            {
                "include_unavailable": True,
                "include_disabled": True,
                "include_values": False,
            },
        )

    def test_pending_control_suppresses_audio_but_only_completed_stop_can_close(
        self,
    ) -> None:
        for command, phase in (
            ("players/cmd/stop", "pending"),
            ("players/cmd/volume_set", "accepted"),
        ):
            self.source.record_intent(
                {
                    "command": command,
                    "phase": phase,
                    "player_ids": ["studio"],
                    "queue_ids": [],
                },
                events.time.time(),
            )
        self.assertEqual(self.source.stop_intents, {})
        self.source.record_intent(
            {
                "command": "players/cmd/stop",
                "phase": "accepted",
                "player_ids": ["studio"],
                "queue_ids": [],
            },
            events.time.time(),
        )
        self.assertIn("studio", self.source.stop_intents)
        parsed = events.intent_record(
            json.dumps(
                {
                    "command": "players/cmd/stop",
                    "phase": "pending",
                    "player_ids": ["studio"],
                    "queue_ids": [],
                }
            )
        )[0]
        self.assertEqual(parsed["phase"], "pending")

    async def test_maintenance_exit_wakes_offline_socket_without_replaying_failure(
        self,
    ) -> None:
        self.source.connected = {"ha": False, "intent": False}
        self.source.transport_reasons = {"ha": "network", "intent": "code"}
        with patch.object(self.source, "transport") as transport:
            await self.source.reseed_after_maintenance()
        self.assertTrue(self.source.reconnect_wakes["ha"].is_set())
        self.assertNotIn("ha", [call.args[0] for call in transport.call_args_list])
        transport.assert_any_call("intent", connected=False, reason="code")

    async def test_stale_other_marker_does_not_erase_owed_reseed(self) -> None:
        self.source.maintenance = True
        self.source.reseed_owed = True
        with (
            patch.object(events, "maintenance_status", return_value="stale"),
            patch.object(self.source, "_write"),
            patch.object(self.source, "emit"),
            patch.object(
                self.source, "reseed_after_maintenance", AsyncMock()
            ) as reseed,
        ):
            await self.source.maintenance_event("changed")
        reseed.assert_awaited_once()

    async def test_event_between_unlink_and_inotify_cannot_skip_reseed(self) -> None:
        with (
            patch.object(events, "maintenance_status", return_value="active"),
            patch.object(self.source, "_write"),
        ):
            self.source.emit({"kind": "transport", "channel": "ma", "connected": True})
        with (
            patch.object(events, "maintenance_status", return_value="absent"),
            patch.object(self.source, "_write"),
            patch.object(
                self.source, "reseed_after_maintenance", AsyncMock()
            ) as reseed,
        ):
            self.source.emit({"kind": "transport", "channel": "ma", "connected": True})
            await self.source.maintenance_event("changed")
            await self.source.maintenance_event("changed")
        reseed.assert_awaited_once()

    async def test_playback_read_carries_native_and_emulated_announcement_claim(
        self,
    ) -> None:
        socket = AsyncMock()
        socket.call.side_effect = (
            lambda command: []
            if command == "player_queues/all"
            else [
                {
                    "player_id": "studio",
                    "available": True,
                    "playback_state": "playing",
                    "current_media": {"media_type": "announcement"},
                }
            ]
        )
        _, players = await self.source.read_playback(socket)
        self.assertTrue(players["studio"].get("announcement"))
        with patch.object(self.source, "announcing", return_value=True):
            _, players = await self.source.read_playback(socket)
        self.assertTrue(players["studio"].get("announcement"))

    async def test_explicit_reconciliation_and_reseed_contain_closed_socket(
        self,
    ) -> None:
        socket = AsyncMock()
        socket.call.side_effect = ConnectionClosedOK(None, None)
        self.source.sockets = {"ha": socket}
        self.source.seeded = {"ha": True}
        with patch.object(self.source, "emit") as emit:
            await self.source.reconcile_current("loss")
            self.assertEqual(emit.call_args.args[0]["status"], "incomplete")
            await self.source.reseed_after_maintenance()
        socket.ws.close.assert_awaited_once()

    async def test_full_reconciliation_marks_only_successfully_read_inventories(
        self,
    ) -> None:
        socket = AsyncMock()
        socket.call.return_value = []
        self.source.sockets = {"ha": socket, "ma": socket}
        self.source.seeded = {"ha": True, "ma": True}
        with (
            patch.object(
                self.source, "read_playback", AsyncMock(return_value=({}, {}))
            ),
            patch.object(self.source, "emit") as emit,
        ):
            await self.source.reconcile_current("loss")
        self.assertEqual(
            emit.call_args.args[0].get("inventories"),
            {
                "players": True,
                "playback": False,
                "providers": True,
                "integrations": True,
            },
        )

    def test_ha_removed_delta_and_disabled_state_retire_exact_scope(self) -> None:
        entry = {"entry_id": "one", "domain": "music_assistant", "state": "setup_error"}
        with patch.object(self.source, "emit") as emit:
            self.source.ha_event({"event": [{"type": "removed", "entry": entry}]}, 1000)
            self.assertTrue(emit.call_args.args[0]["retired"])
            self.assertEqual(emit.call_args.args[0]["scope"], "ha.integration:one")
            self.source.ha_event(
                {
                    "event": [
                        {"type": "updated", "entry": {**entry, "disabled_by": "user"}}
                    ]
                },
                1001,
            )
            self.assertTrue(emit.call_args.args[0]["retired"])
            self.source.ha_event({"event": [{"type": None, "entry": entry}]}, 1002)
            self.assertEqual(emit.call_args.args[0]["scopes"], ["ha.integration:one"])


class BrokerBackoffTests(unittest.TestCase):
    """Only ambiguous producer admission retries; accepted work belongs to shared watch."""

    def test_repeated_failed_publish_uses_bounded_exponential_deadlines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = service.Runtime(Path(directory), recovery.Engine({}))
            action = {
                "type": "publish",
                "event": {"event_id": "one", "source": "smart-home"},
            }
            runtime.engine.state["outbox"]["one"] = action
            deadlines = []
            with patch.object(service.time, "time", return_value=1000):
                for _ in range(8):
                    runtime._broker_receipt(action, {})
                    deadlines.append(runtime.retry_at - 1000)
            self.assertEqual(deadlines[:4], [5, 10, 20, 40])
            self.assertLessEqual(max(deadlines), 300)
            with patch.object(service.time, "time", return_value=1001):
                runtime._broker_receipt(
                    action,
                    {
                        "protocol_version": 1,
                        "durable": True,
                        "source": "smart-home",
                        "event_id": "one",
                        "digest": "a" * 64,
                        "status": "pending",
                        "receipt_id": None,
                    },
                )
            self.assertIsNone(runtime.retry_at)
            self.assertEqual(runtime.engine.state["outbox"], {})

    def test_parallel_state_writers_never_share_a_truncated_temporary(self) -> None:
        barrier = threading.Barrier(2)
        original = common.json.dump

        def interleaved(value: dict, stream: object, **kwargs: object) -> None:
            barrier.wait(timeout=2)
            original(value, stream, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "loss.json"
            records = [
                {"writer": "one", "payload": "a" * 10000},
                {"writer": "two", "payload": "b" * 12000},
            ]
            with (
                patch.object(common.json, "dump", interleaved),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                jobs = [
                    pool.submit(common.atomic_json, path, value) for value in records
                ]
                for job in jobs:
                    job.result(timeout=3)
            self.assertIn(json.loads(path.read_text()), records)
            self.assertEqual(list(path.parent.glob("*.pending")), [])

    def test_failed_reconcile_increases_the_due_event_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = service.Runtime(Path(directory), recovery.Engine({}))
            action = {
                "type": "publish",
                "event": {"event_id": "one", "source": "smart-home"},
            }
            runtime.engine.state["outbox"]["one"] = action
            with patch.object(service.time, "time", return_value=1000):
                runtime._broker_receipt(action, {})
            with patch.object(service.time, "time", return_value=1005):
                runtime._broker_receipt({"type": "reconcile"}, {})
            self.assertEqual(runtime.retry_at, 1015)

    def test_shared_ack_resets_backoff_for_a_later_independent_event(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = service.Runtime(Path(directory), recovery.Engine({}))
            action = {
                "type": "publish",
                "event": {"event_id": "one", "source": "smart-home"},
            }
            runtime.engine.state["outbox"]["one"] = action
            with patch.object(service.time, "time", return_value=1000):
                for _ in range(8):
                    runtime._broker_receipt(action, {})
                runtime._shared_delivery(
                    {
                        "protocol_version": 1,
                        "source": "smart-home",
                        "receipt": {
                            "protocol_version": 1,
                            "durable": True,
                            "source": "smart-home",
                            "event_id": "one",
                            "digest": "a" * 64,
                            "status": "delivered",
                        },
                    }
                )
                later = {
                    "type": "publish",
                    "event": {"event_id": "two", "source": "smart-home"},
                }
                runtime.engine.state["outbox"]["two"] = later
                runtime._broker_receipt(later, {})
            self.assertEqual(runtime.retry_at, 1005)

    def test_other_event_success_does_not_delay_an_ambiguous_event(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = service.Runtime(Path(directory), recovery.Engine({}))
            one = {
                "type": "publish",
                "event": {"event_id": "one", "source": "smart-home"},
            }
            two = {
                "type": "publish",
                "event": {"event_id": "two", "source": "smart-home"},
            }
            runtime.engine.state["outbox"].update(one=one, two=two)
            with patch.object(service.time, "time", return_value=1000):
                runtime._broker_receipt(one, {})
                runtime._broker_receipt(
                    two,
                    {
                        "protocol_version": 1,
                        "durable": True,
                        "source": "smart-home",
                        "event_id": "two",
                        "digest": "a" * 64,
                        "status": "pending",
                    },
                )
            self.assertEqual(runtime.retry_at, 1005)


class SignedLogTests(unittest.TestCase):
    """A private authenticated marker survives real console framing and rejects metadata."""

    def test_ansi_signed_record_is_accepted_but_forged_or_modified_record_is_not(
        self,
    ) -> None:
        payload = {
            "command": "players/cmd/stop",
            "phase": "pending",
            "player_ids": ["studio"],
            "queue_ids": [],
        }
        key = bytes(range(32))
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        signed = {
            **payload,
            "signature": hmac.digest(
                key, b"HA_RECOVERY_INTENT\0" + encoded, "sha256"
            ).hex(),
        }
        prefix = "\x1b[32m2026-11-23 15:40:00.123 INFO (MainThread) [music_assistant.ha_recovery_intent] HA_RECOVERY_INTENT "
        line = prefix + json.dumps(signed) + "\x1b[0m"
        self.assertEqual(events.log_events(line, {}, key)[0]["player_ids"], ["studio"])
        for value, supplied_key in (
            (payload, key),
            (signed, b"x" * 32),
            ({**signed, "player_ids": ["other"]}, key),
            (signed, None),
        ):
            self.assertEqual(
                events.log_events(
                    prefix + json.dumps(value) + "\x1b[0m", {}, supplied_key
                ),
                [],
            )

    def test_signing_key_is_create_once_owned_and_symlinks_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "intent.key"
            with patch.object(intent, "KEY_PATH", path):
                first = intent.read_signing_key()
                self.assertEqual(len(first), 32)
                self.assertEqual(intent.read_signing_key(), first)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                path.chmod(0o644)
                with self.assertRaises(PermissionError):
                    intent.read_signing_key()
                path.unlink()
                target = Path(directory) / "other"
                target.write_bytes(b"x" * 32)
                path.symlink_to(target)
                with self.assertRaises(OSError):
                    intent.read_signing_key()
                self.assertEqual(target.read_bytes(), b"x" * 32)

    def test_helper_signs_only_minimal_payload_and_never_logs_key(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(intent, "KEY_PATH", Path(directory) / "key"),
            patch.object(intent.LOGGER, "info") as log,
        ):
            intent.finish_intent(
                {
                    "command": "players/cmd/stop",
                    "player_ids": ["studio"],
                    "queue_ids": [],
                }
            )
            payload = json.loads(log.call_args.args[1])
            signature = payload.pop("signature")
            key = intent.read_signing_key()
            self.assertEqual(
                signature,
                hmac.digest(
                    key,
                    b"HA_RECOVERY_INTENT\0"
                    + json.dumps(
                        payload, sort_keys=True, separators=(",", ":")
                    ).encode(),
                    "sha256",
                ).hex(),
            )
            self.assertNotIn(key.hex(), str(log.call_args))

    def test_connection_classifier_preserves_auth_and_confirmed_protocol_faults(
        self,
    ) -> None:
        self.assertEqual(
            events.stream_failure(ConnectionClosedOK(None, None)), "network"
        )
        self.assertEqual(events.stream_failure(ConnectionRefusedError()), "network")
        self.assertEqual(events.stream_failure(PermissionError()), "auth")
        self.assertEqual(events.stream_failure(asyncio.QueueFull()), "code")
        self.assertEqual(
            events.stream_failure(json.JSONDecodeError("bad", "", 0)), "code"
        )


if __name__ == "__main__":
    unittest.main()
