#!/usr/bin/env python3
# Copyright (C) 2026 alex-mextner
"""Bounded tests for scenario reconciliation; no network or device actions."""

from __future__ import annotations

import argparse
import asyncio
import copy
import importlib.util
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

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

    def test_same_verified_account_uses_one_receipt_and_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            first_receipt = module.account_receipt_path(config, ACCOUNT)
            second_receipt = module.account_receipt_path(config / ".", ACCOUNT)
            self.assertEqual(first_receipt, second_receipt)
            self.assertNotEqual(
                first_receipt,
                module.account_receipt_path(config, {**ACCOUNT, "uid": "456"}),
            )
            first = module.acquire_account_lock(config, ACCOUNT)
            try:
                with self.assertRaises(BlockingIOError):
                    module.acquire_account_lock(config / ".", ACCOUNT)
                second = module.acquire_account_lock(config, {**ACCOUNT, "uid": "456"})
                os.close(second)
            finally:
                os.close(first)

    def account_args(self, config: Path) -> argparse.Namespace:
        manifest = config / "commands.json"
        manifest.write_text(json.dumps({TV_MARKER: MANIFEST[TV_MARKER]}))
        return argparse.Namespace(
            config=config,
            manifest=manifest,
            repair_legacy=False,
            apply=True,
            journal=config / "old-shared/receipt.json",
        )

    def test_different_accounts_preserve_separate_pending_and_owned_receipts(
        self,
    ) -> None:
        async def overlap(config: Path) -> None:
            ready = asyncio.Event()
            arrived = 0

            class OverlappingCloud(MemoryCloud):
                first_snapshot = True

                async def snapshot(self) -> list[dict[str, Any]]:
                    nonlocal arrived
                    if self.first_snapshot:
                        self.first_snapshot = False
                        arrived += 1
                        if arrived == 2:
                            ready.set()
                        await asyncio.wait_for(ready.wait(), timeout=1)
                    return await super().snapshot()

            first_cloud = OverlappingCloud(failure="no_commit")
            second_cloud = OverlappingCloud()
            args = self.account_args(config)
            second_account = {**ACCOUNT, "uid": "456", "login": "second-owner"}
            results = await asyncio.gather(
                module.reconcile_account(
                    args, first_cloud, ACCOUNT, lambda *_args, **_kwargs: None
                ),
                module.reconcile_account(
                    args, second_cloud, second_account, lambda *_args, **_kwargs: None
                ),
                return_exceptions=True,
            )
            self.assertIsInstance(results[0], module.UncertainWriteError)
            self.assertIsInstance(results[1], dict)
            for account, field in ((ACCOUNT, "pending"), (second_account, "owned")):
                receipt = (
                    config
                    / "backups/alice-media-scenarios"
                    / ("account-" + module.digest({"uid": account["uid"]}))
                    / "receipt.json"
                )
                saved = json.loads(receipt.read_text())
                self.assertEqual(saved["account"], account)
                self.assertTrue(saved[field])
            self.assertFalse(args.journal.exists())

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(overlap(Path(directory)))

    def test_alternate_receipt_cannot_bypass_delayed_create_intent(self) -> None:
        cloud = MemoryCloud(failure="no_commit")
        with tempfile.TemporaryDirectory() as directory:
            args = self.account_args(Path(directory))
            for path in ("one/receipt.json", "two/receipt.json"):
                args.journal = args.config / path
                with self.assertRaises(module.UncertainWriteError):
                    asyncio.run(
                        module.reconcile_account(
                            args, cloud, ACCOUNT, lambda *_args, **_kwargs: None
                        )
                    )
            self.assertEqual(cloud.creates, 1)
            cloud.rows["late-commit"] = {
                **module.build_payload(TV_MARKER, MANIFEST[TV_MARKER]),
                "id": "late-commit",
                "is_active": True,
            }
            result = asyncio.run(
                module.reconcile_account(
                    args, cloud, ACCOUNT, lambda *_args, **_kwargs: None
                )
            )
            self.assertEqual(result["created"], 0)
            self.assertEqual(cloud.creates, 1)
            self.assertEqual(len(cloud.rows), 1)

    def test_same_uid_new_entry_recovers_pending_without_another_create(self) -> None:
        cloud = MemoryCloud(failure="no_commit")
        with tempfile.TemporaryDirectory() as directory:
            args = self.account_args(Path(directory))
            with self.assertRaises(module.UncertainWriteError):
                asyncio.run(
                    module.reconcile_account(
                        args, cloud, ACCOUNT, lambda *_args, **_kwargs: None
                    )
                )
            cloud.rows["late-commit"] = {
                **module.build_payload(TV_MARKER, MANIFEST[TV_MARKER]),
                "id": "late-commit",
                "is_active": True,
            }
            verified_account = {
                **ACCOUNT,
                "entry_id": "replacement-entry",
                "login": "renamed-owner",
            }
            result = asyncio.run(
                module.reconcile_account(
                    args, cloud, verified_account, lambda *_args, **_kwargs: None
                )
            )
            self.assertEqual(result["created"], 0)
            self.assertEqual(cloud.creates, 1)
            receipt = module.account_receipt_path(args.config, verified_account)
            saved = json.loads(receipt.read_text())
            self.assertEqual(saved["account"], verified_account)
            self.assertEqual(saved["pending"], {})
            self.assertTrue(saved["owned"])

    def test_fresh_account_plan_creates_no_persistent_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            args = self.account_args(Path(directory))
            args.apply = False
            result = asyncio.run(
                module.reconcile_account(
                    args, MemoryCloud(), ACCOUNT, lambda *_args, **_kwargs: None
                )
            )
            self.assertEqual(result["planned_create"], 1)
            self.assertFalse((args.config / "backups").exists())

    def test_cli_rejects_journal_override_before_authentication(self) -> None:
        arguments = [
            "provision_alice_media.py",
            "--entry-id",
            "station-entry",
            "--expected-login",
            "owner",
            "--expected-uid",
            "123",
            "--journal",
            "alternate-receipt.json",
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(module.tempfile, "mkdtemp", return_value=directory),
            patch.object(module.sys, "argv", arguments),
            patch.object(module.os, "umask"),
            patch.object(module, "run") as run,
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            self.assertEqual(module.main(), 2)
            run.assert_not_called()

    def test_manifest_refuses_more_than_four_voice_phrases(self) -> None:
        manifest = copy.deepcopy(MANIFEST)
        manifest[TV_MARKER]["phrases"] = [
            "Первый выбор",
            "Второй выбор",
            "Третий выбор",
            "Четвертый выбор",
            "Пятый выбор",
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(manifest))
            with self.assertRaises(module.ConflictError):
                module.load_manifest(path)

    def test_only_proven_application_limit_rejection_clears_write_uncertainty(
        self,
    ) -> None:
        class Response:
            def __init__(self, status, body) -> None:
                self.status, self.body = status, body
                self.headers = {}

            async def json(self) -> object:
                if isinstance(self.body, Exception):
                    raise self.body
                return self.body

        class Session:
            def __init__(self, status, body) -> None:
                self.response = Response(status, body)

            async def request(self, *_args: object, **_kwargs: object) -> Response:
                return self.response

        limit = {
            "status": "error",
            "code": "TRIGGERS_LIMIT_REACHED",
            "message": "Для сценария уже добавлены четыре фразы.",
            "request_id": "42a4ce49-7175-416b-80b4-8fcedc6d4b3c",
        }
        cases = [
            ("post", 200, limit, True),
            ("put", 200, limit, True),
            ("get", 200, limit, False),
            ("post", 500, limit, False),
            (
                "post",
                200,
                {**limit, "code": "VOICE_TRIGGER_PHRASE_IS_ALREADY_TAKEN"},
                False,
            ),
            ("post", 200, {"status": "error", "code": "UNKNOWN_ERROR"}, False),
            ("post", 200, {"code": "TRIGGERS_LIMIT_REACHED"}, False),
            ("post", 200, ValueError("invalid JSON body"), False),
        ]
        for method, status, body, rejected in cases:
            with self.subTest(
                method=method, status=status, body_type=type(body).__name__
            ):
                events = []
                client = module.NativeClient(
                    Session(status, body),
                    lambda stage, saved=events, **data: saved.append(
                        {"stage": stage, **data}
                    ),
                )
                with self.assertRaises(module.ConflictError) as caught:
                    asyncio.run(client.request(method, "/m/v4/user/scenarios", {}))
                self.assertEqual(
                    isinstance(caught.exception, module.RejectedWriteError), rejected
                )
                self.assertTrue(
                    events, "error evidence must precede the raised exception"
                )
                self.assertEqual(events[0]["http_status"], status)
                if rejected:
                    self.assertEqual(
                        caught.exception.provider_code, "TRIGGERS_LIMIT_REACHED"
                    )
                    self.assertEqual(events[0]["app_status"], "error")
                    self.assertEqual(
                        events[0]["provider_code"], "TRIGGERS_LIMIT_REACHED"
                    )
                    self.assertNotIn("message", events[0])

    def test_cloud_error_evidence_omits_messages_and_extra_body_fields(self) -> None:
        class Response:
            status = 200

            def __init__(self, message: str) -> None:
                self.headers = {}
                self.message = message

            async def json(self) -> dict[str, Any]:
                return {
                    "status": "error",
                    "code": "UNKNOWN_ERROR",
                    "message": self.message,
                    "cookie": "never-serialize-this-cookie",
                    "request_id": "42a4ce49-7175-416b-80b4-8fcedc6d4b3c",
                }

        class Session:
            def __init__(self, message: str) -> None:
                self.message = message

            async def request(self, *_args: object, **_kwargs: object) -> Response:
                return Response(self.message)

        cases = [
            (
                "Request failed. Bearer private-value token=also-private",
                "private-value",
            ),
            ('Auth failed: {"password": "hunter2"}', "hunter2"),
            ('Auth failed: {"cookie":"sid=abc123"}', "abc123"),
            (
                'Auth failed: {"authorization":"Basic short-credential"}',
                "short-credential",
            ),
        ]
        for message, credential in cases:
            with self.subTest(credential=credential):
                events = []
                client = module.NativeClient(
                    Session(message),
                    lambda stage, saved=events, **data: saved.append(
                        {"stage": stage, **data}
                    ),
                )
                with self.assertRaises(module.ConflictError):
                    asyncio.run(client.request("post", "/m/v4/user/scenarios", {}))
                self.assertTrue(events)
                serialized = json.dumps(events)
                for value in (
                    credential,
                    "also-private",
                    "never-serialize-this-cookie",
                ):
                    self.assertNotIn(value, serialized)
                self.assertNotIn("message", events[0])
                self.assertEqual(
                    events[0]["provider_request_id"],
                    "42a4ce49-7175-416b-80b4-8fcedc6d4b3c",
                )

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
