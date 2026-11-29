# Copyright (c) 2026 alex-mextner
"""Exercise actual audit receipts and reject incomplete or stale evidence."""

import copy
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

spec = importlib.util.spec_from_file_location(
    "receipt_fixture", Path(__file__).with_name("test_fireplace_media_audit.py")
)
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
audit, confirm = fixture.audit, fixture.confirm


class ReceiptBoundaryControls(unittest.TestCase):
    """Use one encoded input through the real analyze/confirm boundary."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory()
        cls.directory = Path(cls.temp.name)
        cls.inputs = cls.directory / "inputs"
        cls.inputs.mkdir()
        cls.source = fixture.encoded_off_grid_fixture(cls.inputs, repeated=False)
        item = {
            "filename": cls.source.name,
            "bytes": cls.source.stat().st_size,
            "sha256": audit.sha256(cls.source),
        }
        cls.candidate = {
            "id": "actual-encoded-source",
            "url": "https://example.invalid/generated-control",
            "duration_seconds": 28,
            "fire_roi": [0, 0, 1, 1],
            "input_files": [item, copy.deepcopy(item)],
            "input_metadata": {"title": "Generated unique control"},
        }
        audit.CONTEXT.input_dir = cls.inputs
        audit.CONTEXT.log_dir = None
        audit.CONTEXT.deadline = float("inf")
        (cls.directory / "audit" / "review").mkdir(parents=True)
        cls.result = audit.analyze(cls.candidate, cls.directory / "audit")
        cls.manifest = cls.directory / "manifest.json"
        cls.manifest.write_text(json.dumps({"candidates": [cls.candidate]}))

    @classmethod
    def tearDownClass(cls) -> None:
        audit.CONTEXT.input_dir = None
        audit.CONTEXT.log_dir = None
        audit.CONTEXT.deadline = float("inf")
        cls.temp.cleanup()

    def test_real_analysis_is_complete_and_round_trips_to_confirmation(self) -> None:
        self.assertNotIn(self.result["status"], ["blocked", "incomplete_analysis"])
        self.assertTrue(self.result.get("manual_review_media_complete"))
        confirm.require_prior_binding(self.candidate, self.result)

    def test_empty_stale_or_incomplete_tracks_cannot_produce_a_negative(self) -> None:
        mutations = [
            "empty",
            "old_threshold",
            "old_role",
            "signal",
            "timeline",
            "export",
        ]
        for change in mutations:
            prior = copy.deepcopy(self.result)
            scan = prior["audio_analysis"]
            if change == "empty":
                prior["audio_analysis"] = {}
            elif change == "old_threshold":
                scan["threshold"] = 0.985
            elif change == "old_role":
                scan.pop("decision_role", None)
            elif change == "signal":
                scan.update(status="insufficient_signal", matches=[])
            elif change == "timeline":
                scan["full_timeline_seconds"] -= 6
            else:
                prior["manual_review_media_complete"] = False
            with self.subTest(change=change), self.assertRaises(ValueError):
                confirm.require_prior_binding(self.candidate, prior)

    def test_partial_page_is_explicit_and_cannot_be_a_complete_negative(self) -> None:
        samples = np.random.default_rng(5208).normal(0, 1, 10800).astype(np.float32)
        scan = audit.sequence_repeats(samples, 1, audit.COARSE_PROPOSAL_THRESHOLD)
        self.assertTrue(scan["lag_search_limited"])
        prior = copy.deepcopy(self.result)
        prior["source"]["duration_seconds"] = 10800
        prior["video_analysis"] = copy.deepcopy(scan)
        prior["audio_analysis"] = copy.deepcopy(scan)
        confirm.require_prior_binding(self.candidate, prior)
        result = confirm.confirmation_outcome([], 3600, coverage_complete=False)
        self.assertEqual(result["status"], "awaiting_remaining_lag_pages")
        self.assertFalse(result["proposal_coverage_complete"])

    def test_stale_proposer_main_returns_blocked_receipt_and_nonzero_exit(self) -> None:
        prior = {
            "analysis_source_sha": os.environ.get(
                "ANALYSIS_SOURCE_SHA", os.environ.get("GITHUB_SHA")
            ),
            "run_id": os.environ.get("GITHUB_RUN_ID"),
            "runner_environment": "github-hosted",
            "manifest_sha256": audit.sha256(self.manifest),
            "script_sha256": "0" * 64,
            "validator_script_sha256": audit.sha256(
                Path(audit.__file__).with_name("merge_fireplace_pages.py")
            ),
            "results": [self.result],
        }
        path = self.directory / "stale-proposer.json"
        path.write_text(json.dumps(prior))
        output = self.directory / "blocked-confirmation"
        argv = [
            "confirm",
            "--manifest",
            str(self.manifest),
            "--input-directory",
            str(self.inputs),
            "--prior-receipt",
            str(path),
            "--output",
            str(output),
        ]
        with patch.object(sys, "argv", argv):
            self.assertEqual(confirm.main(), 1)
        result = json.loads((output / "confirmation-receipt.json").read_text())
        self.assertEqual(result["results"][0]["status"], "blocked")
        self.assertIn("proposer", result["results"][0]["error"])

    def test_current_proposer_from_another_run_is_rejected_before_decoding(
        self,
    ) -> None:
        prior = {
            "analysis_source_sha": os.environ.get(
                "ANALYSIS_SOURCE_SHA", os.environ.get("GITHUB_SHA")
            ),
            "run_id": "different-ci-run",
            "runner_environment": "github-hosted",
            "manifest_sha256": audit.sha256(self.manifest),
            "script_sha256": audit.sha256(audit.__file__),
            "validator_script_sha256": audit.sha256(
                Path(audit.__file__).with_name("merge_fireplace_pages.py")
            ),
        }
        with self.assertRaisesRegex(ValueError, "Prior proposer"):
            confirm.require_receipt_binding(audit, self.manifest, prior)

    def test_review_export_failure_preserves_diagnostic_and_blocks_completeness(
        self,
    ) -> None:
        audit.CONTEXT.input_dir = self.inputs
        (self.directory / "export-failed" / "review").mkdir(parents=True)
        with patch.object(
            audit,
            "review_matches",
            side_effect=RuntimeError("fixture export budget exhausted"),
        ):
            result = audit.analyze(self.candidate, self.directory / "export-failed")
        self.assertEqual(result["status"], "incomplete_analysis")
        self.assertFalse(result["manual_review_media_complete"])
        self.assertIn("export budget exhausted", result["review_export_error"])

    def test_real_main_success_preserves_binding_in_both_receipts_and_merges(
        self,
    ) -> None:
        prior = {
            "analysis_source_sha": os.environ.get(
                "ANALYSIS_SOURCE_SHA", os.environ.get("GITHUB_SHA")
            ),
            "run_id": os.environ.get("GITHUB_RUN_ID"),
            "runner_environment": "github-hosted",
            "manifest_sha256": audit.sha256(self.manifest),
            "script_sha256": audit.sha256(audit.__file__),
            "validator_script_sha256": audit.sha256(
                Path(audit.__file__).with_name("merge_fireplace_pages.py")
            ),
            "lag_page_index": 0,
            "limits": {
                "threads": 2,
                "work_bytes": audit.MAX_BYTES,
                "script_wall_seconds": 1500,
            },
            "automatically_approved": False,
            "results": [self.result],
        }
        path = self.directory / "fresh-proposer.json"
        path.write_text(json.dumps(prior))
        output = self.directory / "fresh-confirmation"
        argv = [
            "confirm",
            "--manifest",
            str(self.manifest),
            "--input-directory",
            str(self.inputs),
            "--prior-receipt",
            str(path),
            "--output",
            str(output),
        ]
        affinity = os.sched_getaffinity(0)
        try:
            with patch.object(sys, "argv", argv):
                self.assertEqual(confirm.main(), 0)
        finally:
            os.sched_setaffinity(0, affinity)
        overall = output / "confirmation-receipt.json"
        individual = json.loads(
            (output / (self.candidate["id"] + "-confirmation.json")).read_text()
        )
        self.assertTrue(individual.get("proposer_binding_verified"))
        self.assertEqual(individual, json.loads(overall.read_text())["results"][0])
        merger = confirm.load_page_validator()
        result = merger.merge_receipts([path], [overall])
        self.assertTrue(result["coverage_complete"])
        self.assertFalse(result["approved_for_catalog"])

    def test_shorter_audio_track_is_incomplete_at_the_audit_boundary(self) -> None:
        shortened = self.inputs / "shorter.mka"
        subprocess.run(  # noqa: S603 - copy only the deterministic generated control.
            [
                *audit.ffmpeg(),
                "-i",
                str(self.source),
                "-map",
                "0:a:0",
                "-t",
                "25",
                "-c",
                "copy",
                str(shortened),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        candidate = copy.deepcopy(self.candidate)
        candidate["input_files"][1] = {
            "filename": shortened.name,
            "bytes": shortened.stat().st_size,
            "sha256": audit.sha256(shortened),
        }
        output = self.directory / "shorter-track"
        (output / "review").mkdir(parents=True)
        audit.CONTEXT.input_dir = self.inputs
        result = audit.analyze(candidate, output)
        self.assertEqual(result["status"], "incomplete_analysis", result)
        self.assertGreater(
            result["source"]["duration_seconds"]
            - result["audio_analysis"]["full_timeline_seconds"],
            1,
        )
        self.assertLess(
            result["source"]["duration_seconds"]
            - result["audio_analysis"]["full_timeline_seconds"],
            5,
        )


class InvalidMetadataControls(unittest.TestCase):
    """Bad metadata must become a bounded candidate failure, not kill a batch."""

    def test_no_video_stream_and_invalid_rates_raise_value_error(self) -> None:
        for probe in [
            {"streams": [{"codec_type": "audio"}]},
            {"streams": [{"codec_type": "video", "avg_frame_rate": "0/0"}]},
            {"streams": [{"codec_type": "video", "avg_frame_rate": "N/A"}]},
        ]:
            with self.subTest(probe=probe), self.assertRaises(ValueError):
                audit.video_rate(probe)

    def test_malformed_prefix_endpoints_raise_value_error_before_file_access(
        self,
    ) -> None:
        for span in [
            [0, None],
            [0, {}],
            [0, True],
            [False, 20],
            [0, "20"],
            [0, 10**500],
            "20",
        ]:
            for method in ["duration", "source"]:
                with (
                    self.subTest(span=span, method=method),
                    self.assertRaises(ValueError),
                ):
                    if method == "duration":
                        audit.selected_duration({"source_range_seconds": span}, 60)
                    else:
                        audit.select_source_range(
                            {"source_range_seconds": span},
                            Path("unused"),
                            Path("unused"),
                        )

    def test_structured_tool_stdout_excludes_stderr_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            destination = output / "stdout.json"
            result = audit.run(
                "stdout-boundary",
                [
                    sys.executable,
                    "-c",
                    'import sys; print("{} "); print("diagnostic", file=sys.stderr)',
                ],
                output,
                stdout_path=destination,
            )
            self.assertEqual(json.loads(result), {})
            self.assertIn(
                "diagnostic", next(output.glob("*-stdout-boundary.log")).read_text()
            )

    def test_shared_tone_coarse_hits_remain_bounded_proposals(self) -> None:
        rng = np.random.default_rng(778)
        t = np.arange(120000) / 1000
        samples = np.sin(2 * np.pi * 60 * t) + rng.normal(0, 0.01, len(t))
        result = audit.audio_repeats(samples, 1000)
        self.assertTrue(result["matches"])
        self.assertLessEqual(result["candidate_lags_checked"], 64)
        self.assertIn("proposal_only", result["decision_role"])


if __name__ == "__main__":
    unittest.main()
