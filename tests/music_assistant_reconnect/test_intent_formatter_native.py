# Copyright (c) 2026 Alex Mextner
"""Real pinned MA console formatting must preserve authenticated Stop telemetry."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ha_smart_home_events as events
from music_assistant.helpers import ha_recovery_intent as intent


class NativeFormatterTests(unittest.TestCase):
    """Run logger setup only in a disposable, network-isolated CI subprocess."""

    def test_actual_ma_colored_formatter_round_trips_signed_control(self) -> None:
        code = """
import sys
from pathlib import Path
from music_assistant.__main__ import setup_logger
from music_assistant.helpers import ha_recovery_intent as intent
intent.KEY_PATH = Path(sys.argv[2])
setup_logger(sys.argv[1], 'INFO')
intent.finish_intent({'command':'players/cmd/stop','player_ids':['studio'],'queue_ids':[]})
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key_path = root / "intent.key"
            result = subprocess.run(  # noqa: S603 - exact isolated fixture, no service/device commands.
                [sys.executable, "-c", code, str(root), str(key_path)],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
            lines = [
                line
                for line in (result.stdout + result.stderr).splitlines()
                if "HA_RECOVERY_INTENT " in line
            ]
            self.assertEqual(len(lines), 1)
            self.assertIn("\x1b[", lines[0])
            self.assertIn("(MainThread)", lines[0])
            with patch.object(intent, "KEY_PATH", key_path):
                key = intent.read_signing_key()
            normalized = events.log_events(lines[0], {}, key)
            self.assertEqual(normalized[0]["player_ids"], ["studio"])
            self.assertEqual(normalized[0]["command"], "players/cmd/stop")
            self.assertNotIn("signature", json.dumps(normalized))
            self.assertEqual(events.log_events(lines[0], {}, b"x" * 32), [])


if __name__ == "__main__":
    unittest.main()
