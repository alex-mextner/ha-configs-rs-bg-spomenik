# Copyright (c) 2026 alex-mextner
"""Require complete, source-bound coverage of paginated repeat proposals."""

import copy
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location(
    "pagination_audit", ROOT / "scripts/ci/audit_fireplace_media.py"
)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)
merge_path = ROOT / "scripts/ci/merge_fireplace_pages.py"
merge = None
if merge_path.exists():
    spec = importlib.util.spec_from_file_location("fireplace_pages", merge_path)
    merge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(merge)


def fixture_pages() -> list[dict[str, Any]]:
    """Use real signal proposals, rather than mocking the candidate selector."""
    samples = np.random.default_rng(5208).normal(0, 1, 10800).astype(np.float32)
    first = audit.sequence_repeats(samples, 1, audit.COARSE_PROPOSAL_THRESHOLD)
    if "lag_page_count" not in first:
        return [first]
    return [
        audit.sequence_repeats(
            samples, 1, audit.COARSE_PROPOSAL_THRESHOLD, page_index=index
        )
        for index in range(first["lag_page_count"])
    ]


def evidence(pages) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Represent actual audit/native receipt boundaries with exact prior hashes."""
    provenance = {
        "id": "source",
        "input_files": [{"filename": "real.mp4", "bytes": 17, "sha256": "a" * 64}],
        "fire_roi": [0.1, 0.2, 0.3, 0.4],
        "source_range_seconds": [0, 10800],
    }
    result = []
    for index, scan in enumerate(pages):
        coarse = {
            "analysis_source_sha": "b" * 40,
            "script_sha256": merge.script_digest("audit_fireplace_media.py"),
            "validator_script_sha256": merge.script_digest("merge_fireplace_pages.py"),
            "manifest_sha256": "d" * 64,
            "run_id": "actual-run",
            "runner_environment": "github-hosted",
            "lag_page_index": index,
            "limits": {
                "threads": 2,
                "work_bytes": 2147483648,
                "script_wall_seconds": 1500,
            },
            "automatically_approved": False,
            "results": [
                {
                    "id": "source",
                    "status": "requires_native_confirmation",
                    "manual_review_media_complete": True,
                    "provenance": copy.deepcopy(provenance),
                    "source": {
                        "duration_seconds": 10800,
                        "source_range_seconds": [0, 10800],
                    },
                    "video_analysis": copy.deepcopy(scan),
                    "audio_analysis": copy.deepcopy(scan),
                }
            ],
        }
        native = {
            "analysis_source_sha": coarse["analysis_source_sha"],
            "script_sha256": merge.script_digest("confirm_fireplace_pairs.py"),
            "validator_script_sha256": merge.script_digest("merge_fireplace_pages.py"),
            "runner_environment": "github-hosted",
            "input_manifest_sha256": coarse["manifest_sha256"],
            "input_files": copy.deepcopy(provenance["input_files"]),
            "run_id": coarse["run_id"],
            "limits": {"threads": 2, "work_bytes": 2147483648, "wall_seconds": 1200},
            "approved_for_catalog": False,
            "results": [
                {
                    "id": "source",
                    "status": "coarse_hits_not_confirmed",
                    "input_binding_verified": True,
                    "proposer_binding_verified": True,
                    "tracks": {
                        name: {
                            "coarse_proposals": len(scan["matches"]),
                            "coarse_list_may_be_truncated": False,
                            "checks": [
                                {
                                    "coarse": copy.deepcopy(item),
                                    "confirmed": False,
                                    "refined_lag_seconds": item["lag_seconds"],
                                }
                                for item in scan["matches"]
                            ],
                        }
                        for name in ["video_analysis", "audio_analysis"]
                    },
                }
            ],
        }
        result.append((coarse, native))
    return result


def write_evidence(directory, pages) -> tuple[list[Path], list[Path]]:
    """Write canonical JSON bytes and bind native receipts to those exact bytes."""
    paths, native_paths = [], []
    for index, (coarse, original_native) in enumerate(pages):
        path = directory / f"page-{index}.json"
        path.write_text(json.dumps(coarse))
        native = copy.deepcopy(original_native)
        native["prior_receipt_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        native_path = directory / f"native-{index}.json"
        native_path.write_text(json.dumps(native))
        paths.append(path)
        native_paths.append(native_path)
    return paths, native_paths


class PageCoverageControls(unittest.TestCase):
    """Never turn a truncated proposal search into a complete admission receipt."""

    def require_pager(self) -> list[dict[str, Any]]:
        self.assertIsNotNone(merge, "A bounded coverage union must exist")
        pages = fixture_pages()
        self.assertIn(
            "lag_page_index", pages[0], "The old 64-lag cap has no continuation"
        )
        self.assertGreater(pages[0]["candidate_lags_proposed"], 64)
        return pages

    def test_all_real_signal_proposals_are_checked_once_without_raising_page_budget(
        self,
    ) -> None:
        pages = fixture_pages()
        self.assertGreater(pages[0]["candidate_lags_proposed"], 64)
        self.assertIn(
            "lag_page_index", pages[0], "The old 64-lag cap has no continuation"
        )
        ranked = pages[0]["candidate_lags_samples"]
        checked = [lag for page in pages for lag in page["checked_lags_samples"]]
        self.assertEqual(checked, ranked)
        self.assertEqual(len(checked), len(set(checked)))
        self.assertTrue(all(page["candidate_lags_checked"] <= 64 for page in pages))
        self.assertTrue(all(page["lag_search_limited"] for page in pages))
        self.assertEqual(sum(p["candidate_lags_checked"] for p in pages), len(ranked))

    def test_only_complete_union_reports_full_coverage_and_never_auto_approves(
        self,
    ) -> None:
        pages = self.require_pager()
        with tempfile.TemporaryDirectory() as tmp:
            paths, native = write_evidence(Path(tmp), evidence(pages))
            result = merge.merge_receipts(paths, native)
        self.assertTrue(result["coverage_complete"])
        self.assertFalse(result["approved_for_catalog"])
        for scan in result["results"][0]["tracks"].values():
            self.assertEqual(
                scan["candidate_lags_checked"], pages[0]["candidate_lags_proposed"]
            )
            self.assertFalse(scan["lag_search_limited"])

    def test_missing_or_duplicate_page_fails_closed(self) -> None:
        pages = self.require_pager()
        for selected in [evidence(pages)[:-1], evidence(pages) + evidence(pages)[:1]]:
            with (
                self.subTest(count=len(selected)),
                tempfile.TemporaryDirectory() as tmp,
            ):
                paths, native = write_evidence(Path(tmp), selected)
                with self.assertRaises(ValueError):
                    merge.merge_receipts(paths, native)

    def test_changed_input_range_roi_or_analysis_source_cannot_be_combined(
        self,
    ) -> None:
        pages = self.require_pager()
        for key in [
            "input_files",
            "source_range_seconds",
            "fire_roi",
            "analysis_source_sha",
        ]:
            records = evidence(pages)
            coarse, native = records[-1]
            if key == "analysis_source_sha":
                coarse[key] = native[key] = "f" * 40
            elif key == "input_files":
                coarse["results"][0]["provenance"][key][0]["sha256"] = "f" * 64
                native["input_files"][0]["sha256"] = "f" * 64
            else:
                coarse["results"][0]["provenance"][key][0] = 0.5
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                paths, confirmations = write_evidence(Path(tmp), records)
                with self.assertRaises(ValueError):
                    merge.merge_receipts(paths, confirmations)

    def test_missing_native_check_or_wrong_coarse_binding_fails_closed(self) -> None:
        pages = self.require_pager()
        for change in ["unverified", "truncated", "extra_check", "wrong_prior"]:
            records = evidence(pages)
            native = records[0][1]
            result = native["results"][0]
            if change == "unverified":
                result["input_binding_verified"] = False
            elif change == "truncated":
                result["tracks"]["audio_analysis"]["coarse_list_may_be_truncated"] = (
                    True
                )
            elif change == "extra_check":
                result["tracks"]["audio_analysis"]["checks"].append(
                    {"confirmed": False}
                )
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                paths, confirmations = write_evidence(Path(tmp), records)
                if change == "wrong_prior":
                    item = json.loads(confirmations[0].read_text())
                    item["prior_receipt_sha256"] = "0" * 64
                    confirmations[0].write_text(json.dumps(item))
                with self.assertRaises(ValueError):
                    merge.merge_receipts(paths, confirmations)

    def test_reordered_or_omitted_candidate_lag_fails_closed(self) -> None:
        pages = self.require_pager()
        for change in ["order", "missing", "unexpected"]:
            records = evidence(pages)
            scan = records[-1][0]["results"][0]["video_analysis"]
            if change == "order":
                scan["candidate_lags_samples"] = list(
                    reversed(scan["candidate_lags_samples"])
                )
            elif change == "missing":
                scan["checked_lags_samples"] = scan["checked_lags_samples"][:-1]
            else:
                scan["checked_lags_samples"].append(123456)
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                paths, native = write_evidence(Path(tmp), records)
                with self.assertRaises(ValueError):
                    merge.merge_receipts(paths, native)

    def test_incomplete_export_and_missing_proposer_binding_cannot_merge(self) -> None:
        pages = self.require_pager()
        for change in ["export", "proposer", "status"]:
            records = evidence(pages)
            coarse, native = records[0]
            for a, n in records:
                a["results"][0]["manual_review_media_complete"] = True
                n["results"][0]["proposer_binding_verified"] = True
            if change == "export":
                coarse["results"][0]["manual_review_media_complete"] = False
            elif change == "proposer":
                native["results"][0]["proposer_binding_verified"] = False
            else:
                coarse["results"][0]["status"] = "candidate"
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                paths, confirmations = write_evidence(Path(tmp), records)
                with self.assertRaises(ValueError):
                    merge.merge_receipts(paths, confirmations)

    def test_consistently_stale_scripts_cannot_merge_as_current_evidence(self) -> None:
        pages = self.require_pager()
        for receipt_kind, field in [
            (0, "script_sha256"),
            (0, "validator_script_sha256"),
            (1, "script_sha256"),
            (1, "validator_script_sha256"),
        ]:
            records = evidence(pages)
            for pair in records:
                pair[receipt_kind][field] = "0" * 64
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                paths, native = write_evidence(Path(tmp), records)
                with self.assertRaisesRegex(ValueError, "Stale proposer or validator"):
                    merge.merge_receipts(paths, native)

    def test_invalid_timestamps_fail_before_any_native_decode(self) -> None:
        scan = self.require_pager()[0]
        self.assertTrue(scan["matches"])
        for key, value in [
            ("first_start_seconds", -1e9),
            ("first_start_seconds", None),
            ("second_start_seconds", 1e9),
            ("lag_seconds", 1e306),
        ]:
            changed = copy.deepcopy(scan)
            changed["matches"][0][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                merge.validate_scan(changed, 0, 10800)


if __name__ == "__main__":
    unittest.main()
