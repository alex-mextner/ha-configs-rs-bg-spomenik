# Copyright (c) 2026 alex-mextner
"""Reject isolated transients as evidence of a sustained recording loop."""

import importlib.util
import unittest
from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

spec = importlib.util.spec_from_file_location(
    "confirm_pairs", Path(__file__).parents[2] / "scripts/ci/confirm_fireplace_pairs.py"
)
confirm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(confirm)


class SustainedSequenceControls(unittest.TestCase):
    """Distinguish a repeated recording from one shared loud or bright event."""

    def test_one_matching_audio_spike_does_not_prove_eight_seconds_repeat(self) -> None:
        rng = np.random.default_rng(331)
        a = rng.normal(0, 0.001, 128000)
        b = rng.normal(0, 0.001, 128000)
        a[48000] = b[48000] = 100
        result = confirm.sustained_score(a, b, 0.985)
        self.assertFalse(result["confirmed"])

    def test_one_camera_flash_does_not_prove_repeated_fire_motion(self) -> None:
        rng = np.random.default_rng(818)
        a = rng.normal(0, 0.01, (240, 64))
        b = rng.normal(0, 0.01, (240, 64))
        a[90] = b[90] = 100
        result = confirm.sustained_score(a, b, 0.96)
        self.assertFalse(result["confirmed"])

    def test_actual_repeated_broadband_sequence_survives_small_codec_noise(
        self,
    ) -> None:
        rng = np.random.default_rng(711)
        a = rng.normal(0, 0.1, 128000)
        b = a + rng.normal(0, 0.001, len(a))
        result = confirm.sustained_score(a, b, 0.985)
        self.assertTrue(result["confirmed"])

    def test_static_silence_is_not_a_confirmed_recording_loop(self) -> None:
        result = confirm.sustained_score(np.zeros(128000), np.zeros(128000), 0.985)
        self.assertFalse(result["confirmed"])

    def test_fractional_audio_sample_offset_is_refined(self) -> None:
        rng = np.random.default_rng(226)
        a = rng.normal(0, 0.1, 144000)
        dense = resample_poly(a, 8, 1)
        b = dense[3::8]
        result = confirm.best_alignment(a, b, 16000, "audio_analysis")
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["offset_samples"], -0.375)

    def test_changed_input_or_range_rejects_stale_coarse_timestamps(self) -> None:
        original = {
            "id": "a",
            "input_files": [
                {"filename": "source.mp4", "sha256": "a" * 64, "bytes": 10}
            ],
            "fire_roi": [0, 0, 1, 1],
            "source_range_seconds": [0, 100],
        }
        prior = {
            "provenance": original,
            "source": {},
            "video_analysis": {},
            "audio_analysis": {},
        }
        with self.assertRaises(ValueError):
            confirm.require_prior_binding(original, prior)
        for changed in [
            {**original, "source_range_seconds": [0, 99]},
            {
                **original,
                "input_files": [
                    {"filename": "source.mp4", "sha256": "b" * 64, "bytes": 10}
                ],
            },
        ]:
            with (
                self.subTest(changed=changed),
                self.assertRaisesRegex(ValueError, "same input"),
            ):
                confirm.require_prior_binding(changed, prior)

    def test_permitted_long_repeat_is_not_mislabelled_short(self) -> None:
        result = confirm.confirmation_outcome(
            [{"confirmed": True, "refined_lag_seconds": 5400}],
            3600,
            coverage_complete=True,
        )
        self.assertEqual(result["status"], "confirmed_long_repeat")
        self.assertIsNone(result["confirmed_prohibited_shortest_lag_seconds"])
        result = confirm.confirmation_outcome(
            [{"confirmed": True, "refined_lag_seconds": 19.2}],
            3600,
            coverage_complete=True,
        )
        self.assertEqual(result["status"], "confirmed_short_repeat")

    def test_shared_hum_with_different_crackle_does_not_prove_repeat(self) -> None:
        rng = np.random.default_rng(778)
        t = np.arange(144000) / 16000
        hum = np.sin(2 * np.pi * 500 * t)
        a = hum + rng.normal(0, 0.01, len(t))
        b = hum + rng.normal(0, 0.01, len(t))
        result = confirm.best_alignment(a, b, 16000, "audio_analysis")
        self.assertFalse(result["confirmed"])


if __name__ == "__main__":
    unittest.main()
