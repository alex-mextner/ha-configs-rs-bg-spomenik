# Copyright (C) 2026 alex-mextner
"""Ordinary listener startup and release readiness accounting contracts."""

import json
import socket
import subprocess
import unittest
from unittest.mock import patch

import test_manifest_http as fixture

bridge = fixture.bridge
operator = fixture.load("quiet_install_operator")


class NumericListenerStartup(unittest.TestCase):
    """Construct the real configured server while observing hostname lookup use."""

    def test_numeric_listener_does_not_reverse_resolve(self) -> None:
        with patch.object(socket, "getfqdn", return_value="reverse.example") as lookup:
            server = bridge.ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
            self.addCleanup(server.server_close)
        lookup.assert_not_called()
        self.assertEqual(server.server_name, "127.0.0.1")
        self.assertEqual(server.server_port, server.socket.getsockname()[1])
        self.assertEqual(server.server_address, server.socket.getsockname())
        self.assertGreater(server.server_port, 0)

    def test_explicit_hostname_keeps_stdlib_metadata(self) -> None:
        with patch.object(socket, "getfqdn", return_value="reverse.example") as lookup:
            server = bridge.ThreadingHTTPServer(("localhost", 0), bridge.Handler)
            self.addCleanup(server.server_close)
        lookup.assert_called_once_with("127.0.0.1")
        self.assertEqual(server.server_name, "reverse.example")
        self.assertEqual(server.server_port, server.socket.getsockname()[1])


class ReleaseReadinessBudget(unittest.TestCase):
    """Use deterministic ordinary timing without invoking services or devices."""

    def setUp(self) -> None:
        self.context = patch.object(operator, "context", {"phase": "starting-bridge"})
        self.context.start()
        self.addCleanup(self.context.stop)
        self.now = 100.0

    def test_each_operation_uses_only_its_remaining_share(self) -> None:
        with patch.object(operator.time, "monotonic", return_value=109.6):
            self.assertAlmostEqual(
                operator.remaining_timeout("GET bridge", 3, 110), 0.4
            )
        with patch.object(operator.time, "monotonic", return_value=101):
            self.assertEqual(operator.remaining_timeout("GET bridge", 3, 110), 3)
        self.assertEqual(operator.remaining_timeout("ordinary preflight", 5), 5)

    def test_complete_http_probe_receives_only_the_remaining_wall_budget(self) -> None:
        reply = subprocess.CompletedProcess(
            [], 0, json.dumps({"ok": True, "body": {"state": "off"}}), ""
        )
        with (
            patch.object(operator.time, "monotonic", return_value=109.6),
            patch.object(operator.subprocess, "run", return_value=reply) as run,
        ):
            result = operator.read_api(*operator.API_PROBES["projector"], deadline=110)
        self.assertEqual(result, {"state": "off"})
        self.assertAlmostEqual(run.call_args.kwargs["timeout"], 0.4)
        self.assertEqual(
            run.call_args.args[0][-2:], ["--internal-api-probe", "projector"]
        )
        self.assertEqual(len(run.call_args.args[0]), 4)

    def test_elapsed_deadline_names_readiness_instead_of_previous_get(self) -> None:
        operator.context["action"] = (
            "GET http://127.0.0.1:8123/api/states/media_player.projector"
        )
        with (
            patch.object(operator.time, "monotonic", return_value=110),
            self.assertRaisesRegex(
                RuntimeError, "Bridge HTTP readiness deadline expired"
            ) as caught,
        ):
            operator.remaining_timeout("probe bridge HTTP readiness", 3, 110)
        self.assertEqual(
            operator.safe_error(caught.exception)["action"],
            "wait bridge HTTP readiness",
        )

    def test_ready_bridge_preserves_same_pid_and_quiet_guards(self) -> None:
        calls = []

        def pid(expected, *, deadline=None) -> None:
            calls.append(("pid", expected, deadline))
            self.now += 0.2

        def quiet(snapshot, *, deadline=None) -> None:
            calls.append(("quiet", snapshot, deadline))
            self.now += 1.0

        def probe(*, deadline=None) -> None:
            calls.append(("http", deadline))
            self.now += 0.3

        baseline = ("power-revision", "media-digest")
        with (
            patch.object(operator.time, "monotonic", side_effect=lambda: self.now),
            patch.object(operator, "require_bridge_pid", side_effect=pid),
            patch.object(operator, "quiet", side_effect=quiet),
            patch.object(operator, "bridge_off", side_effect=probe),
        ):
            operator.wait_bridge(baseline, "123")
        self.assertEqual(
            calls,
            [
                ("pid", "123", 110),
                ("quiet", baseline, 110),
                ("http", 110),
                ("pid", "123", 110),
            ],
        )
        self.assertEqual(operator.context["phase"], "waiting-bridge-http")
        self.assertTrue(operator.context["readiness"]["confirmed"])
        self.assertAlmostEqual(operator.context["readiness"]["elapsed_seconds"], 1.7)


class ExistingYouTubeRelease(unittest.TestCase):
    """A later ambient release verifies unchanged YouTube postimages explicitly."""

    def test_pinned_installed_mode_never_reapplies_the_old_preimages(self) -> None:
        command = ["python", "reviewed-youtube-helper.py"]
        inputs = ["--spec", "pinned-manifest.json"]
        with (
            patch.object(operator, "helper") as helper,
            patch.object(operator, "emit"),
        ):
            operator.youtube_preflight("verify-installed", command, inputs)
            operator.install_youtube("verify-installed", command, inputs)
        helper.assert_called_once_with(
            "youtube-verify-existing", [*command, "verify-after", *inputs]
        )

    def test_pinned_apply_mode_still_checks_and_applies_with_backup(self) -> None:
        command = ["python", "reviewed-youtube-helper.py"]
        inputs = ["--spec", "pinned-manifest.json"]
        with (
            patch.object(operator, "helper") as helper,
            patch.object(operator, "context", {"youtube_backup": "exact-owned-backup"}),
        ):
            operator.youtube_preflight("apply", command, inputs)
            operator.install_youtube("apply", command, inputs)
        self.assertEqual(
            [call.args[0] for call in helper.call_args_list],
            ["youtube-check", "youtube-apply"],
        )
        self.assertEqual(
            helper.call_args_list[1].args[1],
            [*command, "apply", *inputs, "--archive", str(operator.YOUTUBE_ZIP)],
        )
