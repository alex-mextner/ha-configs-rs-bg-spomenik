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


confirm_spec = importlib.util.spec_from_file_location(
    "fireplace_confirm",
    Path(__file__).parents[2] / "scripts/ci/confirm_fireplace_pairs.py",
)
confirm = importlib.util.module_from_spec(confirm_spec)
confirm_spec.loader.exec_module(confirm)


def encoded_off_grid_fixture(work: Path, *, repeated: bool) -> Path:
    """Encode real frame/sample counts that do not align with the coarse grid."""
    rng = np.random.default_rng(419 if repeated else 528)
    frame_count, sample_count = 28 * 24, 28 * 48000
    cycle = np.full((315 if repeated else frame_count, 36, 64), 75, dtype=np.uint8)
    cycle[:, 14:32, 22:43] = rng.integers(0, 255, (len(cycle), 18, 21), dtype=np.uint8)
    frames = np.tile(cycle, (3, 1, 1))[:frame_count] if repeated else cycle
    frames.tofile(work / "off-grid.gray")
    audio = rng.normal(0, 0.1, 830419 if repeated else sample_count).astype("<f4")
    samples = np.tile(audio, 2)[:sample_count] if repeated else audio
    samples.tofile(work / "off-grid.f32")
    source = work / "off-grid.mkv"
    subprocess.run(  # noqa: S603 - encode only deterministic generated controls.
        [
            *audit.ffmpeg(),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-s",
            "64x36",
            "-r",
            "24",
            "-i",
            str(work / "off-grid.gray"),
            "-f",
            "f32le",
            "-ar",
            "48000",
            "-ac",
            "1",
            "-i",
            str(work / "off-grid.f32"),
            "-t",
            "28",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "flac",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return source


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

    def test_encoded_off_grid_cycles_reach_native_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            work = output / "work"
            work.mkdir()
            (output / "review").mkdir()
            source = encoded_off_grid_fixture(work, repeated=True)
            frames, _ = audit.decode_video(source, work, [0, 0, 1, 1], output)
            results = {
                "video_analysis": (audit.video_repeats(frames, audit.FPS), 315 / 24),
                "audio_analysis": (
                    audit.audio_repeats(
                        audit.decode_audio(source, work, output), audit.RATE
                    ),
                    830419 / 48000,
                ),
            }
            context = confirm.PairContext(audit, source, [0, 0, 1, 1], output)
            for track, (result, period) in results.items():
                with self.subTest(track=track):
                    matches = [
                        m
                        for m in result["matches"]
                        if abs(m["lag_seconds"] - period) < 0.26
                    ]
                    self.assertTrue(matches, (track, period, result))
                    proof = confirm.verify_match(context, matches[0], track, 24)
                    self.assertTrue(proof["confirmed"], proof)
                    self.assertAlmostEqual(
                        proof["refined_lag_seconds"], period, delta=1 / 24
                    )

    def test_native_confirmation_includes_a_repeat_of_the_first_sample(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            work = output / "work"
            work.mkdir()
            (output / "review").mkdir()
            source = encoded_off_grid_fixture(work, repeated=True)
            context = confirm.PairContext(audit, source, [0, 0, 1, 1], output)
            for track, period in [
                ("video_analysis", 315 / 24),
                ("audio_analysis", 830419 / 48000),
            ]:
                with self.subTest(track=track):
                    match = {
                        "first_start_seconds": 0,
                        "second_start_seconds": period,
                        "lag_seconds": period,
                    }
                    proof = confirm.verify_match(context, match, track, 24)
                    self.assertTrue(proof["confirmed"], proof)
                    self.assertAlmostEqual(
                        proof["refined_lag_seconds"], period, delta=1 / 24
                    )

    def test_public_prefix_and_duration_reject_silently_shifted_ranges(self) -> None:
        for span in [[10, 20], [0, float("nan")]]:
            with self.subTest(span=span), self.assertRaises(ValueError):
                audit.selected_duration({"source_range_seconds": span}, 60)
        with self.assertRaises(ValueError):
            audit.validate_duration(float("nan"), 60)

    def test_encoded_unique_motion_and_sound_do_not_confirm_a_loop(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            work = output / "work"
            work.mkdir()
            (output / "review").mkdir()
            source = encoded_off_grid_fixture(work, repeated=False)
            frames, _ = audit.decode_video(source, work, [0, 0, 1, 1], output)
            video = audit.video_repeats(frames, audit.FPS)
            self.assertEqual(video["status"], "no_repeat_detected", video)
            audio = audit.audio_repeats(
                audit.decode_audio(source, work, output), audit.RATE
            )
            self.assertEqual(audio["status"], "no_repeat_detected", audio)
            context = confirm.PairContext(audit, source, [0, 0, 1, 1], output)
            match = {
                "first_start_seconds": 1,
                "second_start_seconds": 14.125,
                "lag_seconds": 13.125,
            }
            proof = confirm.verify_match(context, match, "video_analysis", 24)
            self.assertFalse(proof["confirmed"], proof)
            a = context.decode(1, "video_analysis", "negative-a")
            b = context.decode(14.125, "video_analysis", "negative-b")
            x, y = confirm.motion_pair(a, b[::-1])
            count = min(len(x), len(y))
            self.assertFalse(
                confirm.sustained_score(x[:count], y[:count], 0.96)["confirmed"]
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
            self.assertEqual(prefix, source)
            prefix_frames, _ = audit.decode_video(
                source, work, [0, 0, 1, 1], output, duration_seconds=20
            )
            prefix_audio = audit.decode_audio(source, work, output, duration_seconds=20)
            self.assertEqual(len(prefix_frames), 80)
            self.assertEqual(len(prefix_audio), 20000)
            self.assertEqual(audit.sha256(source), original_sha)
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
