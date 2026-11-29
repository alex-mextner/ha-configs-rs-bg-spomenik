# Copyright (C) 2026 alex-mextner
"""Reject incomplete, stale, or altered evidence at the runtime artifact boundary."""

from __future__ import annotations

import copy
import importlib.util
import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "phone_runtime_artifact_gate", ROOT / "scripts/ci/phone_runtime_artifact.py"
)
artifact = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = artifact
SPEC.loader.exec_module(artifact)


class ArtifactReceiptTests(unittest.TestCase):
    """The package job must consume two complete receipts for this source and run."""

    def setUp(self) -> None:
        self.manifest = {
            "schema": "phone-source-manifest/v1",
            "head": "a" * 40,
            "tree": "b" * 40,
            "files": [
                {
                    "path": "entry.py",
                    "mode": "100755",
                    "git_blob": "c" * 40,
                    "sha256": "d" * 64,
                }
            ],
        }
        self.context = ("123", "1")

    def receipt(self, kind: str) -> dict:
        # These synthetic rows exercise the gate, never serve as actual CI receipts.
        modules = dict.fromkeys(sorted(artifact.REQUIRED_MODULES[kind]), 1)
        modules[next(iter(modules))] += artifact.MIN_TESTS[kind] - len(modules)
        return {
            "schema": "phone-ci-receipt/v1",
            "kind": kind,
            "head": self.manifest["head"],
            "tree": self.manifest["tree"],
            "source_manifest_sha256": artifact.sha256(
                artifact.json_bytes(self.manifest)
            ),
            "run_id": self.context[0],
            "run_attempt": self.context[1],
            "success": True,
            "source_unchanged": True,
            "tests": artifact.MIN_TESTS[kind],
            "discovered": artifact.MIN_TESTS[kind],
            "failures": 0,
            "errors": 0,
            "skips": 0,
            "modules": modules,
            "versions": {"python": artifact.HOST_PYTHON}
            if kind == "host"
            else {"python": "3.14.0", "homeassistant": artifact.HA_VERSION},
        }

    def test_matching_host_and_native_receipts_are_accepted(self) -> None:
        for kind in ("host", "ha"):
            with self.subTest(kind=kind):
                artifact.validate_receipt(
                    self.receipt(kind), kind, self.manifest, self.context
                )

    def test_failed_skipped_empty_or_partial_contracts_are_rejected(self) -> None:
        changes = (
            {"success": False},
            {"source_unchanged": False},
            {"failures": 1},
            {"errors": 1},
            {"skips": 1},
            {"tests": 0, "discovered": 0},
            {"discovered": 501},
            {"tests": True},
            {"success": 1},
            {"failures": False},
            {"schema": "different-schema"},
        )
        for change in changes:
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                artifact.validate_receipt(
                    self.receipt("host") | change, "host", self.manifest, self.context
                )

    def test_receipts_from_another_commit_tree_run_or_attempt_are_rejected(
        self,
    ) -> None:
        for key in ("head", "tree", "run_id", "run_attempt", "source_manifest_sha256"):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                artifact.validate_receipt(
                    self.receipt("host") | {key: "other"},
                    "host",
                    self.manifest,
                    self.context,
                )

    def test_changed_source_bytes_or_executable_mode_invalidate_receipts(self) -> None:
        for field, value in (("sha256", "e" * 64), ("mode", "100644")):
            changed = copy.deepcopy(self.manifest)
            changed["files"][0][field] = value
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                artifact.validate_receipt(
                    self.receipt("host"), "host", changed, self.context
                )

    def test_missing_required_module_or_invented_counts_are_rejected(self) -> None:
        missing = self.receipt("host")
        removed = missing["modules"].pop(next(iter(missing["modules"])))
        missing["modules"]["unrelated"] = removed
        invalid_count = self.receipt("host")
        invalid_count["modules"][next(iter(invalid_count["modules"]))] += 1
        for value in (missing, invalid_count):
            with self.subTest(value=value["modules"]), self.assertRaises(RuntimeError):
                artifact.validate_receipt(value, "host", self.manifest, self.context)

    def test_wrong_interpreter_or_home_assistant_version_is_rejected(self) -> None:
        for kind, versions in (
            ("host", {"python": "3.13.0"}),
            ("ha", {"python": "3.13.5", "homeassistant": artifact.HA_VERSION}),
            ("ha", {"python": "3.14.0", "homeassistant": "2026.8.0"}),
        ):
            with (
                self.subTest(kind=kind, versions=versions),
                self.assertRaises(RuntimeError),
            ):
                artifact.validate_receipt(
                    self.receipt(kind) | {"versions": versions},
                    kind,
                    self.manifest,
                    self.context,
                )

    def test_filesystem_mode_drift_cannot_enter_the_source_manifest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="phone-manifest-mode-") as directory:
            root = Path(directory)
            entry = root / "entry.py"
            entry.write_bytes(b"pass\n")
            entry.chmod(0o600)
            inspections = {
                ("diff", "HEAD", "--exit-code", "--quiet"): b"",
                ("ls-files", "--stage", "-z"): b"100644 "
                + b"a" * 40
                + b" 0\tentry.py\0",
            }
            with (
                patch.object(artifact, "ROOT", root),
                patch.object(
                    artifact, "git", side_effect=lambda *args: inspections[args]
                ),
                self.assertRaisesRegex(RuntimeError, "source_file_mode_drift"),
            ):
                artifact.source_manifest()


class ArtifactArchiveTests(unittest.TestCase):
    """Inspect actual tar members and bytes, including the executable bit."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="phone-artifact-archive-")
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "runtime.tar.gz"
        self.files = {
            "source/entry.py": (b"entry\n", 0o755),
            "dependencies/LICENSE": (b"unchanged license\n", 0o644),
        }

    def rewritten(self, *, changed: str) -> None:
        with tarfile.open(self.path, "w:gz") as stream:
            for name, (original, mode) in self.files.items():
                info = tarfile.TarInfo(name)
                info.mode = (
                    0o644 if changed == "mode" and name.endswith(".py") else mode
                )
                payload = (
                    original + b"altered"
                    if changed == "bytes" and name.endswith(".py")
                    else original
                )
                info.size = len(payload)
                stream.addfile(info, io.BytesIO(payload))
            if changed == "extra":
                info = tarfile.TarInfo("unreviewed.py")
                info.size = 1
                stream.addfile(info, io.BytesIO(b"x"))

    def test_exact_bytes_and_modes_round_trip(self) -> None:
        artifact.archive(self.path, self.files)
        artifact.verify_archive(self.path, self.files)
        with tarfile.open(self.path, "r:gz") as stream:
            self.assertEqual(stream.getmember("source/entry.py").mode, 0o755)

    def test_changed_archive_bytes_modes_and_members_are_rejected(self) -> None:
        for changed in ("bytes", "mode", "extra"):
            self.rewritten(changed=changed)
            with self.subTest(changed=changed), self.assertRaises(RuntimeError):
                artifact.verify_archive(self.path, self.files)

    def test_unsafe_archive_paths_are_rejected_before_publication(self) -> None:
        for name in ("../outside.py", "/absolute.py"):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                artifact.archive(self.path, {name: (b"x", 0o644)})
