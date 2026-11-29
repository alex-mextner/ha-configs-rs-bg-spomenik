# Copyright (C) 2026 alex-mextner
"""Check the visible connection action uses a real ready receiver without media calls."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

SOURCE = (
    Path(__file__).resolve().parents[2]
    / "scripts/host/kodi/plugin.video.hayoutube/phone_pairing.py"
)


def load_ui() -> tuple[Any, Mock]:
    spec = importlib.util.spec_from_file_location("phone_pairing_fixture", SOURCE)
    module = importlib.util.module_from_spec(spec)
    gui = Mock()
    with patch.dict(sys.modules, {"xbmcgui": gui}):
        spec.loader.exec_module(module)
    return module, gui


class PhonePairingUiTests(unittest.TestCase):
    """Pairing code is shown only on demand and excluded from diagnostic records."""

    def setUp(self) -> None:
        self.ui, self.gui = load_ui()
        self.result = {
            "code": "123 456 789 012",
            "expires_in": 300,
            "receiver_name": "Домашний проектор",
        }

    def test_import_does_not_display_dialog_or_start_receiver(self) -> None:
        self.gui.Dialog.assert_not_called()

    def test_real_result_is_displayed_with_phone_instructions_but_not_logged(
        self,
    ) -> None:
        log = Mock()
        with patch.object(self.ui, "request_pairing", return_value=self.result):
            self.ui.show_pairing(log)
        title, message = self.gui.Dialog.return_value.ok.call_args.args
        self.assertEqual("YouTube с телефона", title)  # noqa: RUF001 - expected Russian UI
        self.assertIn(self.result["code"], message)
        self.assertIn("YouTube", message)
        self.assertIn("официальном дополнении YouTube", message)
        self.assertNotIn(self.result["code"], str(log.call_args_list))

    def test_unavailable_backend_shows_no_code_and_does_not_offer_fake_login(
        self,
    ) -> None:
        log = Mock()
        failure = self.ui.PairingError("receiver_not_ready")
        with patch.object(self.ui, "request_pairing", side_effect=failure):
            self.ui.show_pairing(log)
        _, message = self.gui.Dialog.return_value.ok.call_args.args
        self.assertIn("недоступен", message)
        self.assertNotIn(self.result["code"], message)

    def test_expired_code_markup_and_invalid_lifetime_are_rejected(self) -> None:
        for changes in (
            {"code": "[B]fake[/B]"},
            {"expires_in": 0},
            {"expires_in": True},
            {"receiver_name": "[COLOR red]other"},
        ):
            with self.subTest(changes=changes), self.assertRaises(self.ui.PairingError):
                self.ui.validate_pairing({**self.result, **changes})

    def test_helper_only_requests_code_and_never_starts_service(self) -> None:
        with tempfile.TemporaryDirectory(prefix="phone-ui-") as name:
            home = Path(name)
            helper = home / "homeassistant/scripts/host/ha_youtube_cast_service.py"
            helper.parent.mkdir(parents=True)
            helper.write_text("# installed source fixture")
            config = home / ".config/ha-youtube-cast/config.json"
            config.parent.mkdir(parents=True)
            config.write_text("{}")
            response = SimpleNamespace(returncode=0, stdout=json.dumps(self.result))
            with patch.object(self.ui.subprocess, "run", return_value=response) as run:
                result = self.ui.request_pairing(home)
            self.assertEqual(self.result, result)
            self.assertEqual(
                [
                    "/usr/bin/python3",
                    "-I",
                    str(helper),
                    "--config",
                    str(config),
                    "--pair-code",
                ],
                run.call_args.args[0],
            )
            self.assertNotIn("shell", run.call_args.kwargs)
            self.assertEqual(12, run.call_args.kwargs["timeout"])
