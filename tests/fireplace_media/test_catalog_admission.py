# Copyright (c) 2026 alex-mextner
"""Reject partial or invented admission proof; retain exact historical evidence."""

import copy
import importlib.util
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).parents[2]
SPEC = importlib.util.spec_from_file_location(
    "catalog_admission", ROOT / "scripts/ci/admit_fireplace_catalog.py"
)
ADMIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ADMIT)


class CatalogAdmissionTests(unittest.TestCase):
    """Use explicitly fictional inert bytes, never mislabeled production evidence."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bundle = self.root / "docs/fireplace-media/fixture/audit"
        self.bundle.mkdir(parents=True)
        self.ident = "abcdefghijk"
        for number in (0, 1):
            directory = self.bundle / f"page-{number}/audit"
            (directory / "review").mkdir(parents=True)
            image = directory / "review/fixture-whole-timeline.jpg"
            image.write_bytes(b"explicit-inert-unit-fixture-" + str(number).encode())
            self.write(
                directory / "receipt.json",
                {"results": [{"room_review": {"contact_sheet": image.name}}]},
            )
        self.sheet = self.bundle / "page-0/audit/review/fixture-whole-timeline.jpg"
        self.review = {
            "schema": "fireplace-visual-admission/v1",
            "youtube_id": self.ident,
            "real_recording": True,
            "room_visible": True,
            "manual_media_review_complete": True,
            "manual_short_repeat_observed": False,
            "reviewer": "Unit fixture, not an actual reviewer",
            "reviewed_at": "2026-12-06T00:00:00+00:00",
            "reviewed_duration_seconds": 3154,
            "primary_capture_evidence": ["fixture:camera-evidence"],
            "review_media": [
                {
                    "path": self.sheet.relative_to(self.root).as_posix(),
                    "sha256": ADMIT.digest(self.sheet),
                    "kind": "full_source_room_contact_sheet",
                    "actually_viewed": True,
                }
            ],
            "evidence_bundle": self.bundle.relative_to(self.root).as_posix(),
        }
        self.manifest = {
            "candidates": [
                {
                    "id": self.ident,
                    "url": "https://www.youtube.com/watch?v=" + self.ident,
                }
            ]
        }
        self.write(self.bundle / "input-manifest.json", self.manifest)
        self.union = {
            "coverage_complete": True,
            "analysis_source_sha": "a" * 40,
            "audit_script_sha256": "b" * 64,
            "manifest_sha256": "c" * 64,
            "confirmation_script_sha256": "d" * 64,
            "validator_script_sha256": "e" * 64,
            "pages": [{"run_id": "123"}, {"run_id": "123"}],
            "results": [
                {
                    "status": "awaiting_manual_capture_and_room_review",
                    "duration_seconds": 3154,
                }
            ],
            "approved_for_catalog": False,
        }
        self.write(self.bundle / "complete-coverage.json", self.union)
        self.pipeline = {
            "schema": "fireplace-catalog-audit/v1",
            "status": "requires_visual_admission",
            "coverage_complete": True,
            "approved_for_catalog": False,
            "returncode": 0,
            "candidate_id": self.ident,
            "run_id": "123",
            "source_sha": "a" * 40,
        }
        self.refresh_bindings()

    def write(self, path: Path, data: dict) -> None:
        """Write deterministic fixture receipt bytes."""
        path.write_text(json.dumps(data, sort_keys=True) + "\n")

    def refresh_bindings(self) -> None:
        """Bind fixture receipts in the same way as actual pipeline output."""
        self.pipeline["input_manifest_sha256"] = ADMIT.digest(
            self.bundle / "input-manifest.json"
        )
        self.pipeline["union_sha256"] = ADMIT.digest(
            self.bundle / "complete-coverage.json"
        )
        self.review["input_manifest_sha256"] = self.pipeline["input_manifest_sha256"]
        self.review["complete_coverage_sha256"] = self.pipeline["union_sha256"]
        self.write(self.bundle / "pipeline-receipt.json", self.pipeline)

    def test_multi_page_visual_review_binds_its_original_page_sheet(self) -> None:
        ADMIT.verify_visual(self.root, self.bundle, self.review, 3154)
        self.review["review_media"][0]["path"] = (
            (self.bundle / "page-1/audit/review/fixture-whole-timeline.jpg")
            .relative_to(self.root)
            .as_posix()
        )
        self.review["review_media"][0]["sha256"] = ADMIT.digest(
            self.root / self.review["review_media"][0]["path"]
        )
        with self.assertRaisesRegex(ValueError, "thumbnail or short prefix"):
            ADMIT.verify_visual(self.root, self.bundle, self.review, 3154)

    def test_prefix_or_changed_image_cannot_be_called_a_full_visual_review(
        self,
    ) -> None:
        for change in (
            {"reviewed_duration_seconds": 228},
            {"manual_media_review_complete": False},
            {"manual_short_repeat_observed": True},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                ADMIT.verify_visual(
                    self.root, self.bundle, {**self.review, **change}, 3154
                )
        self.sheet.write_bytes(b"changed fixture")
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            ADMIT.verify_visual(self.root, self.bundle, self.review, 3154)

    def test_ordinary_two_page_union_requires_exact_native_recomputation(self) -> None:
        merger = SimpleNamespace(
            merge_receipts=lambda *_args: copy.deepcopy(self.union)
        )
        with patch.object(ADMIT, "module", return_value=merger):
            pipeline, result = ADMIT.verify_union(self.bundle, self.review)
        self.assertEqual(pipeline["run_id"], "123")
        self.assertEqual(result["duration_seconds"], 3154)
        broken = {**self.union, "coverage_complete": False}
        with (
            patch.object(
                ADMIT,
                "module",
                return_value=SimpleNamespace(merge_receipts=lambda *_args: broken),
            ),
            self.assertRaisesRegex(ValueError, "incomplete"),
        ):
            ADMIT.verify_union(self.bundle, self.review)

    def test_partial_original_input_and_forged_union_are_rejected(self) -> None:
        self.manifest["candidates"][0]["source_range_seconds"] = [0, 228]
        self.write(self.bundle / "input-manifest.json", self.manifest)
        self.refresh_bindings()
        with self.assertRaisesRegex(ValueError, "prefix"):
            ADMIT.verify_union(self.bundle, self.review)
        del self.manifest["candidates"][0]["source_range_seconds"]
        self.write(self.bundle / "input-manifest.json", self.manifest)
        self.refresh_bindings()
        self.pipeline["coverage_complete"] = False
        self.write(self.bundle / "pipeline-receipt.json", self.pipeline)
        with self.assertRaisesRegex(ValueError, "partial"):
            ADMIT.verify_union(self.bundle, self.review)

    def test_artifact_bytes_are_compared_without_extracting_or_executing(self) -> None:
        archive = self.root / "actual-unit-artifact.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            for path in self.bundle.rglob("*"):
                if path.is_file():
                    zipped.write(
                        path,
                        "runner/evidence/" + path.relative_to(self.bundle).as_posix(),
                    )
        ADMIT.compare_archive(self.bundle, archive)
        self.sheet.write_bytes(b"fabricated replacement unit bytes")
        with self.assertRaises(ValueError):
            ADMIT.compare_archive(self.bundle, archive)

    def test_historical_seal_rejects_mutated_native_receipts(self) -> None:
        path = self.root / "docs/fireplace-media/fixture/review.json"
        self.write(path, self.review)
        source = {
            "admission": {
                "review_file": path.relative_to(self.root).as_posix(),
                "review_sha256": ADMIT.digest(path),
                "bundle_sha256": ADMIT.bundle_digest(self.bundle),
            }
        }
        ADMIT.preserve_historical_admission(self.root, source)
        self.write(self.bundle / "page-1/audit/receipt.json", {"fabricated": True})
        with self.assertRaisesRegex(ValueError, "changed"):
            ADMIT.preserve_historical_admission(self.root, source)

    def test_previous_git_commit_alone_is_not_approval(self) -> None:
        path = self.root / "previous.json"
        self.write(
            path, {"sources": [{"id": "youtube-abcdefghijk", "selectable": True}]}
        )
        api = SimpleNamespace(
            RAW_ROOT="https://fixed.example",
            CATALOG_PATH="catalog.json",
            fetch=lambda _url: path.read_bytes(),
            trusted_workflow_id=lambda: 123,
            api=lambda _endpoint: {"workflow_runs": []},
        )
        with (
            patch.object(ADMIT, "module", return_value=api),
            self.assertRaisesRegex(ValueError, "no successful main"),
        ):
            ADMIT.known_previous(self.root, path, "a" * 40)


class CatalogPublisherIdentityTests(unittest.TestCase):
    """Require real successful main CI before any generated data PR."""

    def test_rejects_fork_pull_request_or_wrong_revision(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "catalog_publisher", ROOT / "scripts/ci/publish_fireplace_catalog.py"
        )
        publisher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(publisher)
        run = {
            "path": publisher.WORKFLOW,
            "head_sha": "a" * 40,
            "head_branch": "main",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "repository": {"full_name": publisher.REPOSITORY},
            "head_repository": {"full_name": publisher.REPOSITORY},
        }
        publisher.validate_run(run, "a" * 40)
        for change in (
            {"head_sha": "b" * 40},
            {"event": "pull_request"},
            {"conclusion": "failure"},
            {"head_repository": {"full_name": "unrelated/repository"}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                publisher.validate_run({**run, **change}, "a" * 40)
