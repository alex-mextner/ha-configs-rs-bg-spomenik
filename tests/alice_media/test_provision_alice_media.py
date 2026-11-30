#!/usr/bin/env python3
# Copyright (C) 2026 alex-mextner
"""Bounded tests for scenario reconciliation; no network or device actions."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "scripts/provision_alice_media.py"
spec = importlib.util.spec_from_file_location("alice_media_provision", SOURCE)
module = importlib.util.module_from_spec(spec) if SOURCE.exists() else None
if module is not None:
    spec.loader.exec_module(module)

TV_MARKER = "ничего не делай::,,..::.......,"
PROJECTOR_MARKER = "ничего не делай::,,..::.....,:."
MANIFEST = {
    TV_MARKER: {
        "target": "tv",
        "command": "up",
        "name": "Пульт телевизора: вверх",
        "phrases": ["Телевизор вверх", "Вверх на телевизоре"],
    },
    PROJECTOR_MARKER: {
        "target": "projector",
        "command": "up",
        "name": "Пульт проектора: вверх",
        "phrases": ["Проектор вверх"],
    },
}
ACCOUNT = {"entry_id": "station-entry", "login": "owner", "uid": "123"}


def existing_user_scenario() -> dict[str, Any]:
    return {
        "id": "user-existing",
        "name": "Доброе утро",
        "icon": "home",
        "is_active": True,
        "triggers": [
            {"trigger": {"type": "scenario.trigger.voice", "value": "Доброе утро"}}
        ],
        "steps": [
            {
                "type": "scenarios.steps.actions.v2",
                "parameters": {
                    "items": [
                        {
                            "id": "lamp",
                            "type": "step.action.item.device",
                            "value": {
                                "id": "lamp",
                                "capabilities": [
                                    {
                                        "type": "devices.capabilities.on_off",
                                        "state": {"instance": "on", "value": True},
                                    }
                                ],
                            },
                        }
                    ]
                },
            }
        ],
        "settings": {"continue_execution_after_error": False},
    }


def legacy_scenario() -> dict[str, Any]:
    row = existing_user_scenario()
    row.update(id="legacy-pause", name="Телек на паузу", icon="time-circle")
    row["triggers"] = [
        {
            "type": "scenario.trigger.voice",
            "value": "Поставь телевизор на паузу",
            "trigger": {
                "type": "scenario.trigger.voice",
                "value": "Поставь телевизор на паузу",
            },
        }
    ]
    item = row["steps"][0]["parameters"]["items"][0]
    item["id"] = item["value"]["id"] = "old-pause"
    return row


REPAIR = {
    "id": "legacy-pause",
    "name": "Телек на паузу",
    "target": "tv",
    "command": "up",
    "previous_item_id": "old-pause",
    "previous_capability": {
        "type": "devices.capabilities.on_off",
        "state": {"instance": "on", "value": True},
    },
}


class MemoryCloud:
    """Network boundary simulator with real saved definitions and uncertain writes."""

    def __init__(self, rows=(), failure=None) -> None:
        self.rows = {r["id"]: copy.deepcopy(r) for r in rows}
        self.failure = failure
        self.creates = 0
        self.updates = 0

    async def snapshot(self) -> list[dict[str, Any]]:
        return copy.deepcopy(list(self.rows.values()))

    async def detail(self, scenario_id) -> dict[str, Any]:
        return copy.deepcopy(self.rows[scenario_id])

    async def create(self, payload) -> str:
        self.creates += 1
        if self.failure == "no_commit":
            error_message = "network outcome unknown"
            raise TimeoutError(error_message)
        scenario_id = "created-" + str(self.creates)
        self.rows[scenario_id] = {
            **copy.deepcopy(payload),
            "id": scenario_id,
            "is_active": True,
        }
        if self.failure == "after_commit":
            self.failure = None
            error_message = "response lost after server commit"
            raise TimeoutError(error_message)
        return scenario_id

    async def update(self, scenario_id, payload) -> None:
        self.updates += 1
        self.rows[scenario_id] = {
            **copy.deepcopy(payload),
            "id": scenario_id,
            "is_active": True,
        }


class ProvisioningTests(unittest.TestCase):
    """Verify ownership, reconciliation and account boundaries without cloud I/O."""

    def setUp(self) -> None:
        self.assertIsNotNone(module, "Scenario provisioner has not been implemented")

    def run_apply(
        self, cloud, manifest=None, repairs=(), journal=None
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        journal = (
            journal
            if journal is not None
            else {"account": ACCOUNT, "owned": {}, "pending": {}}
        )
        saves = []
        result = asyncio.run(
            module.reconcile(
                cloud,
                manifest or MANIFEST,
                list(repairs),
                journal,
                lambda data: saves.append(copy.deepcopy(data)),
                emit=lambda *_args, **_kwargs: None,
                apply=True,
            )
        )
        return result, journal, saves

    def test_payload_dispatches_only_exact_requested_station_marker(self) -> None:
        payload = module.build_payload(TV_MARKER, MANIFEST[TV_MARKER])
        self.assertEqual(
            payload["steps"],
            [
                {
                    "type": "scenarios.steps.actions.v2",
                    "parameters": {
                        "items": [
                            {
                                "id": "requested-device",
                                "type": "step.action.item.requested_device_with_assistant",
                                "value": {
                                    "type": "devices.capabilities.quasar.server_action",
                                    "state": {
                                        "instance": "text_action",
                                        "value": TV_MARKER,
                                    },
                                },
                            }
                        ]
                    },
                }
            ],
        )
        self.assertEqual(len(payload["triggers"]), 2)

    def test_plan_does_not_create_or_update_cloud_scenarios(self) -> None:
        cloud = MemoryCloud([existing_user_scenario()])
        journal = {"account": ACCOUNT, "owned": {}, "pending": {}}
        result = asyncio.run(
            module.reconcile(
                cloud,
                MANIFEST,
                [],
                journal,
                lambda _: self.fail("plan wrote journal"),
                emit=lambda *_args, **_kwargs: None,
                apply=False,
            )
        )
        self.assertEqual(result["planned_create"], 2)
        self.assertEqual((cloud.creates, cloud.updates), (0, 0))

    def test_second_apply_is_idempotent_and_preserves_unrelated_definitions(
        self,
    ) -> None:
        original = existing_user_scenario()
        cloud = MemoryCloud([original])
        result, journal, _ = self.run_apply(cloud)
        self.assertEqual(result["created"], 2)
        self.run_apply(cloud, journal=journal)
        self.assertEqual((cloud.creates, cloud.updates), (2, 0))
        self.assertEqual(cloud.rows["user-existing"], original)

    def test_lost_success_response_is_reconciled_without_second_create(self) -> None:
        cloud = MemoryCloud(failure="after_commit")
        _result, journal, saves = self.run_apply(
            cloud, manifest={TV_MARKER: MANIFEST[TV_MARKER]}
        )
        self.assertEqual(cloud.creates, 1)
        self.assertEqual(len(cloud.rows), 1)
        self.assertEqual(journal["pending"], {})
        self.assertTrue(
            any(s["pending"] for s in saves), "write must be journaled before POST"
        )
        self.run_apply(
            cloud, manifest={TV_MARKER: MANIFEST[TV_MARKER]}, journal=journal
        )
        self.assertEqual(cloud.creates, 1)

    def test_unknown_absent_create_is_not_replayed_on_rerun(self) -> None:
        cloud = MemoryCloud(failure="no_commit")
        journal = {"account": ACCOUNT, "owned": {}, "pending": {}}
        for _ in range(2):
            with self.assertRaises(module.UncertainWriteError):
                self.run_apply(
                    cloud, manifest={TV_MARKER: MANIFEST[TV_MARKER]}, journal=journal
                )
        self.assertEqual(cloud.creates, 1)
        self.assertTrue(journal["pending"])

    def test_foreign_scenario_with_managed_name_is_not_overwritten(self) -> None:
        row = existing_user_scenario()
        row["name"] = MANIFEST[TV_MARKER]["name"]
        cloud = MemoryCloud([row])
        with self.assertRaises(module.ConflictError):
            self.run_apply(cloud)
        self.assertEqual((cloud.creates, cloud.updates), (0, 0))

    def test_existing_voice_phrase_collision_blocks_all_writes(self) -> None:
        row = existing_user_scenario()
        row["triggers"][0]["trigger"]["value"] = "  ТЕЛЕВИЗОР, ВВЕРХ! "  # noqa: RUF001 - Deliberately vary a Cyrillic voice phrase.
        cloud = MemoryCloud([row])
        with self.assertRaises(module.ConflictError):
            self.run_apply(cloud)
        self.assertEqual((cloud.creates, cloud.updates), (0, 0))

    def test_duplicate_managed_definitions_are_not_silently_adopted(self) -> None:
        payload = module.build_payload(TV_MARKER, MANIFEST[TV_MARKER])
        cloud = MemoryCloud(
            [
                {**payload, "id": "first", "is_active": True},
                {**payload, "id": "second", "is_active": True},
            ]
        )
        with self.assertRaises(module.ConflictError):
            self.run_apply(cloud)
        self.assertEqual((cloud.creates, cloud.updates), (0, 0))

    def test_legacy_repair_keeps_id_phrases_settings_and_other_scenarios(self) -> None:
        legacy = legacy_scenario()
        cloud = MemoryCloud([legacy, existing_user_scenario()])
        self.run_apply(
            cloud, manifest={TV_MARKER: MANIFEST[TV_MARKER]}, repairs=[REPAIR]
        )
        changed = cloud.rows["legacy-pause"]
        for key in ["id", "name", "icon", "settings", "is_active"]:
            self.assertEqual(changed[key], legacy[key])
        self.assertEqual(module.voice_phrases(changed), ["Поставь телевизор на паузу"])
        self.assertEqual(module.action_marker(changed), TV_MARKER)
        self.assertEqual(cloud.rows["user-existing"], existing_user_scenario())

    def test_legacy_repair_precondition_refuses_changed_target_before_any_write(
        self,
    ) -> None:
        legacy = legacy_scenario()
        legacy["steps"][0]["parameters"]["items"][0]["id"] = "different-device"
        cloud = MemoryCloud([legacy])
        with self.assertRaises(module.ConflictError):
            self.run_apply(cloud, repairs=[REPAIR])
        self.assertEqual((cloud.creates, cloud.updates), (0, 0))

    def test_account_mismatch_cannot_reuse_journal(self) -> None:
        journal = {
            "account": {**ACCOUNT, "uid": "someone-else"},
            "owned": {},
            "pending": {},
        }
        with self.assertRaises(module.ConflictError):
            module.bind_account(journal, ACCOUNT)

    def test_disabled_existing_managed_scenario_is_not_reactivated(self) -> None:
        payload = module.build_payload(TV_MARKER, MANIFEST[TV_MARKER])
        cloud = MemoryCloud([{**payload, "id": "paused-by-owner", "is_active": False}])
        with self.assertRaises(module.ConflictError):
            self.run_apply(cloud)
        self.assertEqual((cloud.creates, cloud.updates), (0, 0))

    def test_manifest_rejects_arbitrary_marker_and_duplicate_phrases(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            bad = {"turn everything on": MANIFEST[TV_MARKER]}
            path.write_text(json.dumps(bad))
            with self.assertRaises(module.ConflictError):
                module.load_manifest(path)
            bad = copy.deepcopy(MANIFEST)
            bad[PROJECTOR_MARKER]["phrases"] = ["Телевизор вверх"]
            path.write_text(json.dumps(bad))
            with self.assertRaises(module.ConflictError):
                module.load_manifest(path)

    def test_expired_cookie_refreshes_once_before_account_identity_is_accepted(
        self,
    ) -> None:
        class Reply:
            status = 200

            def __init__(self, user) -> None:
                self.user = user

            async def json(self) -> dict[str, Any]:
                return {"storage": {"user": self.user}}

        class Session:
            refreshes = 0

            async def get(self, *_args: object, **_kwargs: object) -> Reply:
                return Reply(
                    {"uid": "123", "login": "owner"}
                    if self.refreshes
                    else {"uid": "", "login": ""}
                )

            async def refresh_cookies(self) -> bool:
                self.refreshes += 1
                return True

        session = Session()
        uid = asyncio.run(module.verify_identity(session, "owner", "123"))
        self.assertEqual(uid, "123")
        self.assertEqual(session.refreshes, 1)

    def test_wrong_authenticated_account_is_rejected_without_refresh(self) -> None:
        class Reply:
            status = 200

            async def json(self) -> dict[str, Any]:
                return {"storage": {"user": {"uid": "999", "login": "another"}}}

        class Session:
            async def get(self, *_args: object, **_kwargs: object) -> Reply:
                return Reply()

            async def refresh_cookies(self) -> bool:
                error_message = "must not switch an authenticated account silently"
                raise AssertionError(error_message)

        with self.assertRaises(module.ConflictError):
            asyncio.run(module.verify_identity(Session(), "owner", "123"))

    def test_migration_then_default_plan_and_apply_are_idempotent(self) -> None:
        cloud = MemoryCloud([legacy_scenario()])
        manifest = {TV_MARKER: MANIFEST[TV_MARKER]}
        _, journal, _ = self.run_apply(cloud, manifest=manifest, repairs=[REPAIR])
        result = asyncio.run(
            module.reconcile(
                cloud,
                manifest,
                [],
                journal,
                lambda _state: self.fail("plan wrote state"),
                emit=lambda *_args, **_kwargs: None,
                apply=False,
            )
        )
        self.assertEqual((result["planned_create"], result["planned_update"]), (0, 0))
        self.run_apply(cloud, manifest=manifest, journal=journal)
        self.assertEqual((cloud.creates, cloud.updates), (1, 1))
        self.assertIn("legacy-pause", journal["legacy"])

    def test_recorded_legacy_alias_must_still_match_its_name_and_marker(self) -> None:
        cloud = MemoryCloud([legacy_scenario()])
        manifest = {TV_MARKER: MANIFEST[TV_MARKER]}
        _, journal, _ = self.run_apply(cloud, manifest=manifest, repairs=[REPAIR])
        cloud.rows["legacy-pause"]["name"] = "Changed by user"
        with self.assertRaises(module.ConflictError):
            self.run_apply(cloud, manifest=manifest, journal=journal)
        self.assertEqual((cloud.creates, cloud.updates), (1, 1))

    def test_definite_rejection_clears_intent_and_allows_later_retry(self) -> None:
        class RejectionCloud(MemoryCloud):
            reject = True

            async def create(self, payload) -> str:
                if self.reject:
                    self.reject = False
                    self.creates += 1
                    raise module.RejectedWriteError(429)
                return await super().create(payload)

        cloud = RejectionCloud()
        manifest = {TV_MARKER: MANIFEST[TV_MARKER]}
        journal = {"account": ACCOUNT, "owned": {}, "pending": {}}
        with self.assertRaises(module.RejectedWriteError):
            self.run_apply(cloud, manifest=manifest, journal=journal)
        self.assertEqual(journal["pending"], {})
        self.run_apply(cloud, manifest=manifest, journal=journal)
        self.assertEqual(cloud.creates, 2)
        self.assertEqual(len(cloud.rows), 1)

    def test_only_explicit_auth_or_rate_limit_rejections_are_definitive(self) -> None:
        class Response:
            def __init__(self, status) -> None:
                self.status = status
                self.headers = {}

        class Session:
            def __init__(self, status) -> None:
                self.status = status

            async def request(self, *_args: object, **_kwargs: object) -> Response:
                return Response(self.status)

        for status in (401, 403, 429, 408, 500, 502):
            with self.subTest(status=status):
                client = module.NativeClient(
                    Session(status), lambda *_args, **_kwargs: None
                )
                try:
                    asyncio.run(client.request("post", "/m/v4/user/scenarios", {}))
                except module.ConflictError as error:
                    self.assertEqual(
                        isinstance(error, module.RejectedWriteError),
                        status in (401, 403, 429),
                    )
                else:
                    self.fail("HTTP failure was accepted")

    def test_same_verified_account_contends_across_different_receipts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            first_receipt = config / "one/receipt.json"
            second_receipt = config / "two/receipt.json"
            self.assertNotEqual(first_receipt, second_receipt)
            first = module.acquire_account_lock(config, ACCOUNT)
            try:
                with self.assertRaises(BlockingIOError):
                    module.acquire_account_lock(config / ".", ACCOUNT)
                second = module.acquire_account_lock(config, {**ACCOUNT, "uid": "456"})
                os.close(second)
            finally:
                os.close(first)

    def test_shipped_manifest_has_complete_disjoint_tv_and_projector_commands(
        self,
    ) -> None:
        data = module.load_manifest(ROOT / "packages/alice_media_commands.json")
        required = {
            "up",
            "down",
            "left",
            "right",
            "ok",
            "back",
            "home",
            "menu",
            "play",
            "pause",
            "stop",
            "volume_up",
            "volume_down",
            "mute",
            "unmute",
        }
        for target in ("tv", "projector"):
            commands = {
                row["command"] for row in data.values() if row["target"] == target
            }
            self.assertTrue(required <= commands)
        self.assertEqual(
            len(data), len({(row["target"], row["command"]) for row in data.values()})
        )


if __name__ == "__main__":
    unittest.main()
