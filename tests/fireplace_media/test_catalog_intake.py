# Copyright (c) 2026 alex-mextner
"""Keep full-media intake separate from owner exceptions and metadata claims."""

import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[2]
SPEC = importlib.util.spec_from_file_location(
    "catalog_audit", ROOT / "scripts/ci/run_fireplace_catalog_audit.py"
)
PIPELINE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PIPELINE)


class IntakeContractTests(unittest.TestCase):
    """Exercise source boundaries and truthful owner exceptions."""

    def setUp(self) -> None:
        self.item = {
            "id": "abcdefghijk",
            "url": "https://www.youtube.com/watch?v=abcdefghijk",
            "duration_seconds": 3154,
            "fire_roi": [0.1, 0.2, 0.4, 0.5],
            "provenance_status": "candidate",
        }

    def selected(self, **change: object) -> dict:
        return PIPELINE.selected_candidate(
            {"candidates": [{**self.item, **change}]}, "abcdefghijk"
        )

    def test_shorter_complete_recording_is_not_rejected_by_duration(self) -> None:
        self.assertEqual(self.selected()["duration_seconds"], 3154)

    def test_refuses_private_provider_url_or_automatic_approval(self) -> None:
        for change in (
            {"url": "http://127.0.0.1/private"},
            {"url": self.item["url"] + "&token=secret"},
            {"provenance_status": "approved"},
            {"source_range_seconds": [0, 228]},
            {"input_files": {"video": "prefix.mp4"}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.selected(**change)

    def test_refuses_unknown_duration_and_outside_region(self) -> None:
        for change in (
            {"duration_seconds": 0},
            {"duration_seconds": True},
            {"duration_seconds": float("nan")},
            {"fire_roi": [0.8, 0.1, 0.5, 0.5]},
            {"fire_roi": [0.1, 0.1, 0, 0.5]},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.selected(**change)

    def test_catalog_preserves_real_source_identity_and_honest_seasons(self) -> None:
        catalog = json.loads((ROOT / "scripts/host/kodi_fireplaces.json").read_text())
        selected = {s["id"]: s for s in catalog["sources"] if s.get("selectable")}
        self.assertGreaterEqual(len(selected), 5)
        self.assertGreaterEqual(len({x["content_id"] for x in selected.values()}), 5)
        for ident in ("youtube-WEwmnDa2s9k", "youtube-q87NJ-696WM"):
            self.assertEqual(selected[ident]["themes"], ["halloween"])
            self.assertEqual(
                selected[ident]["scene_family"], "autumn-stone-hearth-pumpkins"
            )
            self.assertNotEqual(selected[ident]["verification"]["status"], "approved")
        for ident in (
            "local-fogforest-christmas-room-30m",
            "local-aframe-winter-house-90m",
        ):
            self.assertEqual(selected[ident]["themes"], ["christmas"])
        self.assertEqual(selected["youtube-nHLrPFCkhN4"]["themes"], [])
        self.assertEqual(
            selected["youtube-nHLrPFCkhN4"]["verification"]["status"], "candidate"
        )
        for item in selected.values():
            self.assertTrue(item["theme_evidence"])
            self.assertTrue(item["scene_family_evidence"])
