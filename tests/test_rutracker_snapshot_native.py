"""Native Transmission row formatting with synthetic torrents and no RPC calls."""

# Preserve standalone unittest discovery and the repository's assertion convention.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import importlib
import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
NATIVE_AVAILABLE = (
    importlib.util.find_spec("homeassistant") is not None
    and importlib.util.find_spec("transmission_rpc") is not None
)

if NATIVE_AVAILABLE:
    importlib.import_module("homeassistant")
    from homeassistant.components.transmission.helpers import format_torrent
    from transmission_rpc import Torrent


@unittest.skipUnless(
    NATIVE_AVAILABLE, "Requires the pinned native HA and transmission-rpc dependencies"
)
class NativeTransmissionSnapshotTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the complete production handler with the actual library row type."""

    def setUp(self) -> None:
        """Import only the snapshot component, without integration setup or RPC."""
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        package_name = "_native_transmission_snapshot_fixture"
        package = ModuleType(package_name)
        package.__path__ = [str(ROOT / "custom_components/rutracker_transmission")]
        sys.modules[package_name] = package
        self.module = importlib.import_module(package_name + ".transmission_snapshot")
        self.assertIs(self.module.format_torrent, format_torrent)
        self.api = SimpleNamespace(
            url="http://native.invalid:9091/transmission/rpc",
            get_torrents=Mock(),
        )
        self.module.async_get_config_entry = Mock(
            return_value=SimpleNamespace(runtime_data=SimpleNamespace(api=self.api))
        )
        self.hass = SimpleNamespace(
            data={},
            async_add_executor_job=AsyncMock(side_effect=lambda job: job()),
        )
        self.call = SimpleNamespace(
            hass=self.hass, data={"entry_id": "selected-native-entry"}
        )

    async def test_real_native_rows_preserve_hashes_errors_and_duplicate_names(
        self,
    ) -> None:
        """Read the real hash property and preserve the public response spelling."""
        self.api.get_torrents.return_value = [
            Torrent(
                fields={
                    "id": identity,
                    "hashString": letter * 40,
                    "name": "Same title",
                    "status": 4,
                    "percentDone": 0.5,
                    "uploadRatio": 1.25,
                    "eta": 20,
                    "addedDate": 1,
                    "doneDate": 0,
                    "downloadDir": "/synthetic/downloads",
                    "labels": ["synthetic"],
                    "errorString": error,
                }
            )
            for identity, letter, error in [
                (7, "A", "Synthetic disk error"),
                (8, "b", ""),
            ]
        ]
        response = await self.module.async_get_torrents(self.call)
        rows = response["torrents"]
        self.assertEqual([row["id"] for row in rows], [7, 8])
        self.assertEqual([row["name"] for row in rows], ["Same title", "Same title"])
        self.assertEqual([row["hash_string"] for row in rows], ["a" * 40, "b" * 40])
        self.assertEqual(
            [row["error_string"] for row in rows], ["Synthetic disk error", ""]
        )
        self.assertEqual([row["percent_done"] for row in rows], ["50.00%", "50.00%"])
        self.assertTrue(all("hashString" not in row for row in rows))
        self.assertFalse(response["playback_supported"])
        self.module.async_get_config_entry.assert_called_once_with(
            self.hass, "transmission", "selected-native-entry"
        )
        self.api.get_torrents.assert_called_once_with(timeout=self.module.RPC_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
