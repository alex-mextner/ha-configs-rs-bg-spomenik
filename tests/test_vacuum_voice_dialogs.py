# Copyright (C) 2026 alex-mextner
"""Private Dialogs protocol keeps retries and slow responses request-scoped."""

from __future__ import annotations

import asyncio
import importlib
import unittest
from copy import deepcopy
from pathlib import Path
from runpy import run_path

load_modules = run_path(str(Path(__file__).with_name("test_vacuum_voice_engine.py")))[
    "load_modules"
]


class DialogsTests(unittest.IsolatedAsyncioTestCase):
    """No unauthenticated executor and no global shared response slot."""

    def setUp(self) -> None:
        load_modules()
        self.module = importlib.import_module("vacuum_voice_engine_tests.dialogs")
        self.calls = []
        self.gate = None

        async def command(text: str) -> dict:
            self.calls.append(text)
            if self.gate:
                await self.gate.wait()
            return {"ok": True, "message": text}

        self.dialogs = self.module.Dialogs(
            "private-skill", {"owner"}, command, timeout=0.01
        )
        self.payload = {
            "version": "1.0",
            "session": {
                "skill_id": "private-skill",
                "session_id": "session",
                "message_id": 1,
                "user": {"user_id": "owner"},
            },
            "request": {"type": "SimpleUtterance", "command": "убери кухню"},
        }

    def tearDown(self) -> None:
        self.dialogs.close()

    async def test_unknown_skill_or_user_fails_before_command(self) -> None:
        for key in ("skill_id", "user"):
            data = deepcopy(self.payload)
            data["session"][key] = (
                "other" if key == "skill_id" else {"user_id": "other"}
            )
            with (
                self.subTest(key=key),
                self.assertRaises(self.module.DialogsDeniedError),
            ):
                await self.dialogs.handle(data)
        self.assertEqual(self.calls, [])

    async def test_empty_allowlist_is_closed(self) -> None:
        self.dialogs.user_ids = set()
        with self.assertRaises(self.module.DialogsDeniedError):
            await self.dialogs.handle(self.payload)
        self.assertEqual(self.calls, [])

    async def test_identical_message_is_dispatched_once(self) -> None:
        results = await asyncio.gather(
            self.dialogs.handle(self.payload), self.dialogs.handle(self.payload)
        )
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(results[0], results[1])

    async def test_slow_request_survives_deadline_and_retry(self) -> None:
        self.gate = asyncio.Event()
        response = await self.dialogs.handle(self.payload)
        self.assertIn("обработ", response["response"]["text"])
        await self.dialogs.handle(self.payload)
        self.assertEqual(len(self.calls), 1)
        self.gate.set()
        await asyncio.sleep(0)
        response = await self.dialogs.handle(self.payload)
        self.assertEqual(response["response"]["text"], "убери кухню")
        self.assertEqual(len(self.calls), 1)

    async def test_different_sessions_receive_their_own_response(self) -> None:
        other = deepcopy(self.payload)
        other["session"]["session_id"] = "another"
        other["request"]["command"] = "убери спальню"
        first, second = await asyncio.gather(
            self.dialogs.handle(self.payload), self.dialogs.handle(other)
        )
        self.assertEqual(first["response"]["text"], "убери кухню")
        self.assertEqual(second["response"]["text"], "убери спальню")

    async def test_same_message_with_changed_text_is_rejected(self) -> None:
        await self.dialogs.handle(self.payload)
        self.payload["request"]["command"] = "убери все"
        with self.assertRaises(self.module.DialogsDeniedError):
            await self.dialogs.handle(self.payload)
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
