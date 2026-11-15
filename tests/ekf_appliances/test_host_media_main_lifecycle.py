# The repository runs these checks with stdlib unittest; preserve its assertions.
# Keep the existing nonpackage pytest/unittest sibling-import convention.
# ruff: noqa: INP001, PT009, PT027
"""Lifecycle and private logging for the scoped main-branch media adapter."""

import importlib.util
import json
import logging
import signal
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]


class MediaMainLifecycleTests(unittest.TestCase):
    """Exercise termination cleanup and real rotating-log permissions."""

    def setUp(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "host_media_main_lifecycle", ROOT / "scripts/host/ha-host-actions.py"
        )
        self.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.host)

    def test_sigterm_closes_controller_and_server(self) -> None:
        controller, server = Mock(), Mock()
        server.serve_forever.side_effect = lambda: self.host._stop_media_server(
            signal.SIGTERM, None
        )
        with (
            patch.object(self.host, "_MEDIA", controller),
            patch.object(self.host, "KODI_MEDIA_ENABLED", new=True),
            patch.object(self.host, "_media_controller", return_value=controller),
            patch.object(self.host, "ThreadingHTTPServer", return_value=server),
            patch.object(self.host, "_media_audit") as audit,
            patch.object(self.host.signal, "signal") as register,
            patch("builtins.print"),
            self.assertRaises(SystemExit) as stopped,
        ):
            self.host.main()
        self.assertEqual(stopped.exception.code, 0)
        register.assert_called_once_with(signal.SIGTERM, self.host._stop_media_server)
        controller.start_monitor.assert_called_once_with()
        controller.close.assert_called_once_with()
        server.server_close.assert_called_once_with()
        self.assertEqual(audit.call_args_list[-1].args, ("completion",))

    def test_logging_omits_private_fields_and_keeps_rotated_files_private(self) -> None:
        logger = logging.getLogger("isolated-media-fixture")
        original_handlers = tuple(logger.handlers)

        def clean_handlers() -> None:
            for handler in tuple(logger.handlers):
                if handler not in original_handlers:
                    logger.removeHandler(handler)
                    handler.close()

        self.addCleanup(clean_handlers)
        with tempfile.TemporaryDirectory(prefix="ha-media-log-test-") as folder:
            directory = Path(folder)
            with (
                patch.object(self.host.tempfile, "mkdtemp", return_value=folder),
                patch.object(self.host.logging, "getLogger", return_value=logger),
                patch("builtins.print"),
            ):
                self.host._media_audit(
                    "media_queue",
                    outcome="queued",
                    files=10,
                    cookie_header="fixture-private",
                    media_title="fixture-title",
                )
                handler = logger.handlers[0]
                handler.maxBytes = 90
                self.host._media_audit("media_queue", outcome="queued", files=10)
                self.host._media_audit("completion", outcome="stopped")
                handler.flush()
                logs = list(directory.glob("events.jsonl*"))
                self.assertGreaterEqual(len(logs), 2)
                for path in logs:
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    text = path.read_text()
                    self.assertNotIn("fixture-private", text)
                    self.assertNotIn("fixture-title", text)
                    for line in text.splitlines():
                        self.assertIn("stage", json.loads(line))
