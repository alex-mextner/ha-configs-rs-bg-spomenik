"""Independent controls for repeated motion and sound, never static-wall pHashes."""
import importlib.util
import unittest
from pathlib import Path
import numpy as np

spec = importlib.util.spec_from_file_location(
    "fireplace_audit", Path(__file__).parents[1] / "scripts/ci/audit_fireplace_media.py"
)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)

class RepeatedMediaControls(unittest.TestCase):
    def test_short_video_cycle_is_detected_amid_a_static_room(self):
        rng = np.random.default_rng(8201)
        cycle = np.full((28, 24, 40), 75, dtype=np.uint8)
        cycle[:, 12:22, 15:25] = rng.integers(0, 255, (28, 10, 10), dtype=np.uint8)
        frames = np.tile(cycle, (16, 1, 1))
        result = audit.video_repeats(frames, 4)
        self.assertEqual(result["status"], "repeat_detected")
        self.assertTrue(any(abs(m["lag_seconds"] - 7) < 0.3 for m in result["matches"]))

    def test_unique_motion_inside_static_room_is_not_a_repeat(self):
        rng = np.random.default_rng(901)
        frames = np.full((600, 24, 40), 75, dtype=np.uint8)
        frames[:, 12:22, 15:25] = rng.integers(0, 255, (600, 10, 10), dtype=np.uint8)
        result = audit.video_repeats(frames, 4)
        self.assertEqual(result["status"], "no_repeat_detected")
        self.assertEqual(result["matches"], [])

    def test_static_wall_cannot_prove_any_loop_period(self):
        frames = np.full((200, 24, 40), 75, dtype=np.uint8)
        result = audit.video_repeats(frames, 4)
        self.assertEqual(result["status"], "insufficient_motion")
        self.assertEqual(result["matches"], [])

    def test_audio_repetition_is_detected_independently(self):
        rng = np.random.default_rng(941)
        cycle = rng.normal(0, 0.1, 17300).astype(np.float32)
        result = audit.audio_repeats(np.tile(cycle, 8), 1000)
        self.assertEqual(result["status"], "repeat_detected")
        self.assertTrue(any(abs(m["lag_seconds"] - 17.3) < 0.003 for m in result["matches"]))

    def test_unique_random_audio_has_no_repeated_recording(self):
        rng = np.random.default_rng(145)
        result = audit.audio_repeats(rng.normal(0, 0.1, 120000).astype(np.float32), 1000)
        self.assertEqual(result["status"], "no_repeat_detected")
        self.assertEqual(result["matches"], [])

    def test_silence_cannot_be_approved_as_nonrepeating_audio(self):
        result = audit.audio_repeats(np.zeros(120000, dtype=np.float32), 1000)
        self.assertEqual(result["status"], "insufficient_signal")

if __name__ == "__main__":
    unittest.main()
