# Copyright (c) 2026 alex-mextner
"""Protect candidate-only discovery and the user's 52-minute recordings."""

import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "fireplace_discovery",
    Path(__file__).parents[2] / "scripts/ci/discover_fireplace_media.py",
)
discovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(discovery)


class CandidateDiscoveryControls(unittest.TestCase):
    """Check that source claims never become automatic playback permission."""

    def test_52_minute_recording_is_preserved_without_approval(self) -> None:
        player = {
            "videoDetails": {
                "lengthSeconds": "3154",
                "title": "No AI real fireplace",
                "author": "Camera operator",
                "channelId": "UCtest",
            }
        }
        item = discovery.candidate_from_metadata("nHLrPFCkhN4", player, {}, "operator")
        self.assertEqual(item["duration_seconds"], 3154)
        self.assertEqual(item["verification"]["status"], "candidate")
        self.assertIsNone(item["verification"]["real_recording"])
        self.assertIsNone(item["verification"]["room_visible"])
        self.assertIsNone(item["verification"]["video_loop_seconds"])
        self.assertIsNone(item["verification"]["audio_loop_seconds"])
        self.assertFalse(item["selectable"])

    def test_creator_ai_disclosure_is_rejected_even_with_real_title(self) -> None:
        player = {"videoDetails": {"lengthSeconds": "7200", "title": "REAL fireplace"}}
        initial = {
            "nested": [
                {
                    "howThisWasMadeSectionViewModel": {
                        "bodyHeader": {"content": "Made with AI"}
                    }
                }
            ]
        }
        item = discovery.candidate_from_metadata(
            "q87NJ-696WM", player, initial, "search"
        )
        self.assertEqual(item["verification"]["status"], "rejected")
        self.assertIn("creator_ai_disclosure", item["reasons"])
        self.assertFalse(item["selectable"])

    def test_queue_keeps_review_history_and_ignores_catalog_ids(self) -> None:
        previous = {
            "candidates": [
                {
                    "youtube_id": "Loo-v-Jbnwg",
                    "notes": "needs room proof",
                    "verification": {"status": "candidate"},
                }
            ]
        }
        found = [
            {"youtube_id": "hxIOUY-lYls"},
            {"youtube_id": "Loo-v-Jbnwg"},
            {"youtube_id": "newVideoID1"},
        ]
        queue = discovery.merge_candidates(previous, found, {"hxIOUY-lYls"})
        self.assertEqual(
            {x["youtube_id"] for x in queue["candidates"]},
            {"Loo-v-Jbnwg", "newVideoID1"},
        )
        kept = next(x for x in queue["candidates"] if x["youtube_id"] == "Loo-v-Jbnwg")
        self.assertEqual(kept["notes"], "needs room proof")


if __name__ == "__main__":
    unittest.main()
