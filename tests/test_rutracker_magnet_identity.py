"""Reject conflicting magnet identities before native creation or authority."""

# Preserve nonpackage discovery and concrete unittest assertion contexts.
# ruff: noqa: INP001, PT009
from __future__ import annotations

import base64
import copy
import runpy
import types
import unittest
from pathlib import Path

creation = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_creation_intent.py")))
)


class MagnetIdentityTests(unittest.IsolatedAsyncioTestCase):
    """Exercise actual Add validation with the existing offline HTTP boundary."""

    def context(self, magnet: str) -> object:
        """Use fresh requests and state for every canonical identity example."""
        boundary = creation.CreationIntentTests("runTest")
        boundary.setUp()
        runtime = boundary.hass.data[boundary.m.DOMAIN]
        runtime["cache"]["rt-20"]["magnet"] = magnet
        boundary.responses = [boundary._response()]
        return boundary

    async def test_conflicting_btih_is_rejected_before_creation(self) -> None:
        """Different BTIH values cannot select an arbitrary lock or native torrent."""
        first, second = "a" * 40, "b" * 40
        encoded = base64.b32encode(bytes.fromhex(first)).decode()
        for left, right in (
            (first, second),
            (second, first),
            (encoded, second),
            ("%61" * 40, second),
            ("a" * 64, "b" * 64),
        ):
            with self.subTest(left=left, right=right):
                magnet = f"magnet:?xt=urn:btih:{left}&xt=urn:btih:{right}"
                boundary = self.context(magnet)
                before = copy.deepcopy(boundary.hass.data)
                result = await boundary.m._handle_add(boundary.hass, boundary.call)
                self.assertFalse(result["ok"])
                self.assertEqual(
                    result["error"], "Conflicting BTIH values in magnet link."
                )
                self.assertEqual(boundary.hass.data, before)
                self.assertEqual(boundary.events, [])
                boundary.session.get.assert_not_called()
                boundary.session.post.assert_not_called()
                boundary.m._record_media_source.assert_not_awaited()

    async def test_identical_canonical_aliases_keep_one_creation_identity(self) -> None:
        """Hex, base32 and percent-encoded aliases share the exact original lock."""
        digest = "a" * 40
        encoded = base64.b32encode(bytes.fromhex(digest)).decode()
        for alias in (digest, digest.upper(), encoded, "%61" * 40):
            with self.subTest(alias=alias):
                magnet = (
                    f"magnet:?xt=urn:btih:{digest}&xt=urn:btih:{alias}&xt=urn:btmh:x"
                )
                boundary = self.context(magnet)
                result = await boundary.m._handle_add(boundary.hass, boundary.call)
                self.assertTrue(result["ok"])
                self.assertEqual(boundary.events, ["instance", "add"])
                self.assertEqual(
                    boundary.requests[0]["json"]["params"]["filename"], magnet
                )
                binding = boundary.m._source_recovery_binding(boundary.cfg)
                repeated = boundary.m._source_creation_lock(
                    boundary.hass, binding, magnet
                )
                plain = boundary.m._source_creation_lock(
                    boundary.hass, binding, f"magnet:?xt=urn:btih:{digest}"
                )
                self.assertIs(repeated, plain)
                source = boundary.m._record_media_source.await_args.args[2]
                self.assertEqual(
                    source["creation_instance"],
                    {"id": 7, "daemon_epoch": creation.CREATED_EPOCH},
                )

    async def test_existing_single_and_repeated_hash64_input_is_preserved(self) -> None:
        """Validation does not narrow previously accepted generic hash input."""
        digest = "c" * 64
        for suffix in ("", "&xt=urn:btih:" + digest.upper()):
            with self.subTest(suffix=suffix):
                magnet = f"magnet:?xt=urn:btih:{digest}{suffix}"
                boundary = self.context(magnet)
                result = await boundary.m._handle_add(boundary.hass, boundary.call)
                self.assertTrue(result["ok"])
                self.assertEqual(
                    boundary.requests[0]["json"]["params"]["filename"], magnet
                )
                binding = boundary.m._source_recovery_binding(boundary.cfg)
                self.assertIs(
                    boundary.m._source_creation_lock(boundary.hass, binding, magnet),
                    boundary.m._source_creation_lock(
                        boundary.hass, binding, f"magnet:?xt=urn:btih:{digest}"
                    ),
                )


if __name__ == "__main__":
    unittest.main()
