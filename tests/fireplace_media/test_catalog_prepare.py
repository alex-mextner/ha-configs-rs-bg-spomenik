# Copyright (c) 2026 alex-mextner
"""Exercise actual discovery handoff, seasonal request bounds and metadata limits."""

import importlib.util
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).parents[2]
SPEC = importlib.util.spec_from_file_location(
    "catalog_prepare", ROOT / "scripts/ci/prepare_fireplace_audit.py"
)
PREPARE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PREPARE)


class CatalogQueueTests(unittest.TestCase):
    """Ensure future discovered rows actually reach audits without being approved."""

    def candidate(self, ident: str = "abcdefghijk") -> dict:
        return {
            "youtube_id": ident,
            "title": "Fictional filmed room fixture",
            "duration_seconds": 3154,
            "selectable": False,
            "reasons": [],
            "verification": {"status": "candidate"},
        }

    def test_actual_queue_contributes_work_alongside_curated_intake(self) -> None:
        row = self.candidate()
        result = PREPARE.prepare(
            {"version": 1, "candidates": [row]},
            {"candidates": [{"id": "bcdefghijkl", "duration_seconds": 7200}]},
            {"sources": []},
        )
        self.assertEqual(
            result["selection"]["selected_ids"], ["abcdefghijk", "bcdefghijkl"]
        )
        self.assertEqual(result["selection"]["runnable_discovery_rows"], 1)
        self.assertEqual(result["candidates"][0]["fire_roi"], [0, 0, 1, 1])
        self.assertEqual(result["candidates"][0]["provenance_status"], "candidate")
        self.assertFalse(row["selectable"])
        self.assertFalse(result["selection"]["metadata_grants_approval"])

    def test_unknown_rejected_duplicate_and_known_rows_never_enter_audit(self) -> None:
        unknown = self.candidate("bcdefghijkl")
        unknown["duration_seconds"] = None
        rejected = self.candidate("cdefghijklm")
        rejected["reasons"] = ["creator_ai_disclosure"]
        duplicate = self.candidate("defghijklmn")
        result = PREPARE.prepare(
            {"candidates": [self.candidate(), unknown, rejected, duplicate, duplicate]},
            {"candidates": []},
            {"sources": [{"youtube_id": "abcdefghijk"}]},
        )
        self.assertEqual(result["candidates"], [])

    def test_manual_request_does_not_create_an_unreviewed_intake(self) -> None:
        with self.assertRaises(ValueError):
            PREPARE.prepare(
                {"candidates": []},
                {"candidates": []},
                {"sources": []},
                requested=["abcdefghijk"],
            )

    def test_curated_roi_for_same_discovered_recording_is_used_once(self) -> None:
        selected = PREPARE.prepare(
            {"candidates": [self.candidate()]},
            {"candidates": [{"id": "abcdefghijk", "fire_roi": [0.1, 0.2, 0.3, 0.4]}]},
            {"sources": []},
        )
        self.assertEqual(len(selected["candidates"]), 1)
        self.assertEqual(selected["candidates"][0]["fire_roi"], [0.1, 0.2, 0.3, 0.4])

    def test_seasonal_queries_rotate_room_types_without_more_requests(self) -> None:
        ambient = PREPARE.ambient_module()
        autumn = ambient.fireplace_profile(date(2026, 10, 1))
        winter = ambient.fireplace_profile(date(2026, 12, 6))
        summer = ambient.fireplace_profile(date(2026, 6, 6))
        self.assertIn("Halloween", autumn.queries[-1])
        self.assertIn("Christmas", winter.queries[-1])
        self.assertNotIn("Halloween", " ".join(summer.queries))
        self.assertNotIn("Christmas", " ".join(summer.queries))
        for profile in (autumn, winter, summer):
            self.assertEqual(len(ambient.index_sources(profile)), 5)
            self.assertEqual(profile.seeds, ambient.FIREPLACES.seeds)
        self.assertNotEqual(
            summer.queries[1],
            ambient.fireplace_profile(date(2026, 6, 13)).queries[1],
        )

    def test_unrelated_feed_walks_do_not_use_audit_slots(self) -> None:
        ambient = PREPARE.ambient_module()
        rows = [
            {"title": "Walking tour through a city"},
            {"title": "Walking past a real fireplace room"},
            {"title": "Unclear title requires metadata"},
        ]
        self.assertEqual(ambient.fireplace_index_items(rows), rows[1:])
