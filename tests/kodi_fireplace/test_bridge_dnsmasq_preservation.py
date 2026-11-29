"""Keep the deployed DHCP behavior when installing the split fireplace bridge."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_manifest_http import load

bridge = load("ha-host-actions")


class BridgePreservationTests(unittest.TestCase):
    """Exercise the live DNS overlay without any real network or Docker action."""

    def setUp(self) -> None:
        process_guard = patch.object(
            subprocess,
            "Popen",
            side_effect=AssertionError("unexpected_real_subprocess"),
        )
        process_guard.start()
        self.addCleanup(process_guard.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "dnsmasq-dhcp.conf"
        self.original = (
            "# host reservation\ndhcp-host=aa:bb:cc:dd:ee:01,192.168.0.2 # main\n"
        )
        self.config.write_text(self.original)

    def test_dry_run_uses_existing_dnsmasq_and_preserves_its_config(self) -> None:
        with (
            patch.object(bridge._dnsmasq_backend, "config", self.config),
            patch.object(
                bridge._dnsmasq_backend, "container_running", return_value=True
            ),
            patch.object(bridge, "router_cmd") as router,
        ):
            result = bridge.network_pin(
                {"mac": "aa:bb:cc:dd:ee:02", "ip": "192.168.0.3", "dry_run": True}
            )
        self.assertEqual(result["source"], "dnsmasq")
        self.assertTrue(result["changed"])
        self.assertEqual(self.config.read_text(), self.original)
        router.assert_not_called()

    def test_current_host_reservation_stays_protected(self) -> None:
        with (
            patch.object(bridge._dnsmasq_backend, "config", self.config),
            patch.object(
                bridge._dnsmasq_backend, "container_running", return_value=True
            ),
            patch.object(bridge, "_self_lan_ip", return_value="192.168.0.2"),
            self.assertRaisesRegex(bridge.InvalidInput, "protected_reservation"),
        ):
            bridge.network_unpin({"mac": "aa:bb:cc:dd:ee:01"})
        self.assertEqual(self.config.read_text(), self.original)

    def test_failed_validation_restores_bind_mounted_inode_in_place(self) -> None:
        before_inode = self.config.stat().st_ino
        with (
            patch.object(bridge._dnsmasq_backend, "config", self.config),
            patch.object(
                bridge._dnsmasq_backend,
                "validate",
                side_effect=RuntimeError("invalid"),
            ),
            patch.object(bridge._dnsmasq_backend, "restart") as restart,
            self.assertRaisesRegex(RuntimeError, "invalid"),
        ):
            bridge._dnsmasq_apply("invalid replacement\n", dry_run=False, action="pin")
        self.assertEqual(self.config.stat().st_ino, before_inode)
        self.assertEqual(self.config.read_text(), self.original)
        restart.assert_called_once_with()

    def test_inventory_keeps_dnsmasq_reservations_visible(self) -> None:
        result = subprocess.CompletedProcess(
            [], 0, json.dumps({"devices": [{"mac": "aa:bb:cc:dd:ee:01"}]}), ""
        )
        with (
            patch.object(bridge._dnsmasq_backend, "config", self.config),
            patch.object(bridge, "router_cmd", return_value=result),
        ):
            inventory = bridge.network_inventory({})
        self.assertEqual(inventory["devices"][0]["reserved_ip"], "192.168.0.2")
        self.assertEqual(inventory["devices"][0]["reserved_source"], "dnsmasq")

    def test_missing_dnsmasq_never_falls_back_to_disabled_router_dhcp(self) -> None:
        result = subprocess.CompletedProcess([], 0, '{"enabled": false}', "")
        with (
            patch.object(bridge._dnsmasq_backend, "config", self.config),
            patch.object(
                bridge._dnsmasq_backend,
                "container_running",
                return_value=False,
            ),
            patch.object(bridge, "router_cmd", return_value=result) as router,
            self.assertRaisesRegex(RuntimeError, "no_managed_dhcp_source"),
        ):
            bridge.network_pin(
                {"mac": "aa:bb:cc:dd:ee:02", "ip": "192.168.0.3", "dry_run": True}
            )
        self.assertEqual(router.call_count, 1)
        self.assertEqual(router.call_args.args[0], ["dhcp", "show", "--json"])
