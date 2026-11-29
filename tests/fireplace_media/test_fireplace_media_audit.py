# Copyright (c) 2026 alex-mextner
"""Independent controls for repeated motion and sound, never static-wall pHashes."""

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

spec = importlib.util.spec_from_file_location(
    "fireplace_audit", Path(__file__).parents[2] / "scripts/ci/audit_fireplace_media.py"
)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


class RepeatedMediaControls(unittest.TestCase):
    """Check actual short cycles and guard against static-scene false positives."""

    def test_short_video_cycle_is_detected_amid_a_static_room(self) -> None:
        rng = np.random.default_rng(8201)
        cycle = np.full((28, 24, 40), 75, dtype=np.uint8)
        cycle[:, 12:22, 15:25] = rng.integers(0, 255, (28, 10, 10), dtype=np.uint8)
        frames = np.tile(cycle, (16, 1, 1))
        result = audit.video_repeats(frames, 4)
        self.assertEqual(result["status"], "repeat_detected")
        self.assertTrue(any(abs(m["lag_seconds"] - 7) < 0.3 for m in result["matches"]))

    def test_unique_motion_inside_static_room_is_not_a_repeat(self) -> None:
        rng = np.random.default_rng(901)
        frames = np.full((600, 24, 40), 75, dtype=np.uint8)
        frames[:, 12:22, 15:25] = rng.integers(0, 255, (600, 10, 10), dtype=np.uint8)
        result = audit.video_repeats(frames, 4)
        self.assertEqual(result["status"], "no_repeat_detected")
        self.assertEqual(result["matches"], [])

    def test_static_wall_cannot_prove_any_loop_period(self) -> None:
        frames = np.full((200, 24, 40), 75, dtype=np.uint8)
        result = audit.video_repeats(frames, 4)
        self.assertEqual(result["status"], "insufficient_motion")
        self.assertEqual(result["matches"], [])

    def test_audio_repetition_is_detected_independently(self) -> None:
        rng = np.random.default_rng(941)
        cycle = rng.normal(0, 0.1, 17300).astype(np.float32)
        result = audit.audio_repeats(np.tile(cycle, 8), 1000)
        self.assertEqual(result["status"], "repeat_detected")
        self.assertTrue(
            any(abs(m["lag_seconds"] - 17.3) < 0.003 for m in result["matches"])
        )

    def test_unique_random_audio_has_no_repeated_recording(self) -> None:
        rng = np.random.default_rng(145)
        result = audit.audio_repeats(
            rng.normal(0, 0.1, 120000).astype(np.float32), 1000
        )
        self.assertEqual(result["status"], "no_repeat_detected")
        self.assertEqual(result["matches"], [])

    def test_silence_cannot_be_approved_as_nonrepeating_audio(self) -> None:
        result = audit.audio_repeats(np.zeros(120000, dtype=np.float32), 1000)
        self.assertEqual(result["status"], "insufficient_signal")

    def test_long_repeat_is_measured_instead_of_reported_absent(self) -> None:
        rng = np.random.default_rng(104)
        period = rng.normal(0, 1, 14804).astype(np.float32)
        result = audit.sequence_repeats(np.tile(period, 3), 4, 0.985)
        self.assertEqual(result["status"], "repeat_detected")
        self.assertTrue(
            any(abs(m["lag_seconds"] - 3701) < 0.01 for m in result["matches"])
        )

    def test_private_input_hash_mismatch_stops_before_decode(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "input.mp4").write_bytes(b"altered")
            files = [{"filename": "input.mp4", "sha256": "0" * 64, "bytes": 7}]
            with self.assertRaisesRegex(ValueError, "SHA256"):
                audit.validate_input_files(files, directory)

    def test_unaligned_source_start_is_not_silently_changed(self) -> None:
        with self.assertRaisesRegex(ValueError, "prefix"):
            audit.select_source_range(
                {"source_range_seconds": [1.5, 20]}, Path("unused.mkv"), Path("unused")
            )

    def test_encoded_short_video_and_audio_cycles(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            work = output / "work"
            work.mkdir()
            rng = np.random.default_rng(781)
            cycle = np.full((28, 36, 64), 75, dtype=np.uint8)
            cycle[:, 16:32, 24:40] = rng.integers(0, 255, (28, 16, 16), dtype=np.uint8)
            np.tile(cycle, (12, 1, 1)).tofile(work / "fixture.gray")
            sound = rng.normal(0, 0.1, 131072).astype("<f4")
            np.tile(sound, 6).tofile(work / "fixture.f32")
            source = work / "fixture.mp4"
            # Encode only generated fixture files with the fixed FFmpeg command.
            subprocess.run(  # noqa: S603
                [
                    *audit.ffmpeg(),
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "gray",
                    "-s",
                    "64x36",
                    "-r",
                    "4",
                    "-i",
                    str(work / "fixture.gray"),
                    "-f",
                    "f32le",
                    "-ar",
                    "8000",
                    "-ac",
                    "1",
                    "-i",
                    str(work / "fixture.f32"),
                    "-t",
                    "84",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "20",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "32k",
                    str(source),
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            original_sha = audit.sha256(source)
            prefix = audit.select_source_range(
                {"source_range_seconds": [0, 20]}, source, output
            )
            self.assertEqual(audit.sha256(source), original_sha)
            prefix_probe = audit.run(
                "probe-prefix",
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(prefix),
                ],
                output,
                10,
            )
            self.assertAlmostEqual(float(prefix_probe), 20, delta=0.3)
            frames, _ = audit.decode_video(source, work, [0, 0, 1, 1], output)
            video = audit.video_repeats(frames, 4)
            audio = audit.audio_repeats(audit.decode_audio(source, work, output), 1000)
            self.assertTrue(
                any(abs(m["lag_seconds"] - 7) < 0.3 for m in video["matches"])
            )
            self.assertTrue(
                any(abs(m["lag_seconds"] - 16.384) < 0.003 for m in audio["matches"])
            )


if __name__ == "__main__":
    unittest.main()
