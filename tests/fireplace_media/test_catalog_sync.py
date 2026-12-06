# Copyright (c) 2026 alex-mextner
"""Protect catalog history, source identity, CI lineage and writer preimages."""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parents[2]
SPEC = importlib.util.spec_from_file_location(
    "catalog_sync", ROOT / "scripts/host/ha_kodi_fireplace_catalog_sync.py"
)
SYNC = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = SYNC
SPEC.loader.exec_module(SYNC)


def encoded(value: dict) -> bytes:
    """Encode exact deterministic fixture bytes."""
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


class CatalogSynchronizationTests(unittest.TestCase):
    """Exercise the real writer against isolated files without network or actors."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.catalog = self.root / "catalog.json"
        self.state = self.root / "private/baseline.json"
        self.state.parent.mkdir()
        self.data = json.loads((ROOT / "scripts/host/kodi_fireplaces.json").read_text())
        self.raw = encoded(self.data)
        self.catalog.write_bytes(self.raw)
        self.catalog.chmod(0o640)
        self.baseline = {
            "schema": "fireplace-catalog-baseline/v1",
            "source_sha": "a" * 40,
            "catalog_sha256": SYNC.checksum(self.raw),
            "catalog_generation": self.data["catalog_generation"],
            "catalog_contract_version": SYNC.CONTRACT,
        }
        SYNC.write_json(self.state, self.baseline)
        self.policy = self.root / "fireplace-policy.json"
        self.policy.write_bytes(
            b'{"shows":{"known":7},"preferences":{"known":"favorite"}}\n'
        )

    def candidate(self) -> dict:
        """Make a distinct fictional source, explicitly limited to the unit fixture."""
        result = copy.deepcopy(self.data)
        result["catalog_generation"] += 1
        result["previous_catalog_sha256"] = self.baseline["catalog_sha256"]
        result["sources"].append(
            {
                "id": "youtube-abcdefghijk",
                "kind": "youtube",
                "youtube_id": "abcdefghijk",
                "content_id": "recording-abcdefghijk",
                "selectable": True,
                "title": "Fictional unit fixture",
                "duration_seconds": 3154,
                "themes": [],
                "theme_evidence": ["fixture:visual"],
                "scene_family": "fixture-independent-room",
                "scene_family_evidence": ["fixture:visual"],
                "verification": {
                    "status": "approved",
                    "real_recording": True,
                    "room_visible": True,
                    "video_loop_seconds": "none",
                    "audio_loop_seconds": "none",
                    "evidence": ["fixture:full-native-union"],
                },
                "admission": {
                    "evidence": ["fixture:visual-admission"],
                    "review_sha256": "d" * 64,
                },
            }
        )
        return result

    def apply(self, candidate: dict) -> dict:
        """Apply fixture data through the real transaction and shared lock."""
        raw = encoded(candidate)
        release = SYNC.ReviewedCatalog("b" * 40, 123, SYNC.checksum(raw))
        with SYNC.catalog_lock(self.state):
            return SYNC.apply_catalog(
                self.catalog, self.state, raw, release, self.baseline["catalog_sha256"]
            )

    def test_catalog_growth_preserves_old_sources_owner_mode_and_show_history(
        self,
    ) -> None:
        policy = self.policy.read_bytes()
        owner = (self.catalog.stat().st_uid, self.catalog.stat().st_gid)
        result = self.apply(self.candidate())
        self.assertEqual(self.policy.read_bytes(), policy)
        self.assertEqual(stat.S_IMODE(self.catalog.stat().st_mode), 0o640)
        self.assertEqual(
            (self.catalog.stat().st_uid, self.catalog.stat().st_gid), owner
        )
        self.assertEqual(
            result["catalog_sha256"], SYNC.checksum(self.catalog.read_bytes())
        )
        self.assertEqual(
            json.loads(self.catalog.read_bytes())["sources"][:-1], self.data["sources"]
        )
        backup = (
            self.state.parent
            / "catalog-backups"
            / (self.baseline["catalog_sha256"] + ".json")
        )
        self.assertEqual(backup.read_bytes(), self.raw)
        self.assertFalse(self.state.with_suffix(".pending.json").exists())

    def test_cannot_remove_lena_or_change_an_existing_local_cache(self) -> None:
        missing, changed = self.candidate(), self.candidate()
        missing["sources"] = [
            s for s in missing["sources"] if s["id"] != "youtube-nHLrPFCkhN4"
        ]
        local = next(
            s for s in changed["sources"] if s["id"] == "local-aframe-winter-house-90m"
        )
        local["sha256"] = "0" * 64
        for candidate in (missing, changed):
            with self.assertRaises(SYNC.CatalogError):
                self.apply(candidate)
            self.assertEqual(self.catalog.read_bytes(), self.raw)

    def test_metadata_or_unknown_recurrence_cannot_admit_a_recording(self) -> None:
        for field, value in (
            ("real_recording", None),
            ("room_visible", False),
            ("video_loop_seconds", 82.15),
            ("audio_loop_seconds", None),
        ):
            candidate = self.candidate()
            candidate["sources"][-1]["verification"][field] = value
            with self.subTest(field=field), self.assertRaises(SYNC.CatalogError):
                self.apply(candidate)
            self.assertEqual(self.catalog.read_bytes(), self.raw)

    def test_new_owner_exception_or_unbound_admission_cannot_be_added(self) -> None:
        exception, missing = self.candidate(), self.candidate()
        exception["sources"][-1]["selection"] = {
            "basis": "user_selected",
            "evidence": ["fixture:invented-request"],
        }
        del missing["sources"][-1]["admission"]
        for candidate in (exception, missing):
            with self.assertRaises(SYNC.CatalogError):
                self.apply(candidate)

    def test_existing_candidate_promotion_also_requires_bound_admission(self) -> None:
        candidate = self.candidate()
        admitted = candidate["sources"].pop()
        original = copy.deepcopy(admitted)
        original["selectable"] = False
        del original["admission"]
        old = copy.deepcopy(self.data)
        old["sources"].append(original)
        candidate["sources"].append(admitted)
        SYNC.preserve_installed(old, candidate)
        del admitted["admission"]
        with self.assertRaisesRegex(SYNC.CatalogError, "admission_missing"):
            SYNC.preserve_installed(old, candidate)

    def test_operator_context_is_exact_and_expires_after_release(self) -> None:
        with SYNC.catalog_lock(self.state) as held:
            held.validate(self.state)
            with self.assertRaisesRegex(SYNC.CatalogError, "not_held"):
                held.validate(self.state.parent / "another.json")
        with self.assertRaisesRegex(SYNC.CatalogError, "not_held"):
            held.validate(self.state)

    def test_current_installation_ahead_of_main_is_not_downgraded(self) -> None:
        candidate = self.candidate()
        candidate["catalog_generation"] = self.baseline["catalog_generation"]
        with (
            patch.object(SYNC, "api") as api,
            self.assertRaisesRegex(SYNC.CatalogError, "downgrade"),
        ):
            SYNC.lineage(
                self.baseline, candidate, "c" * 40, SYNC.checksum(encoded(candidate))
            )
        api.assert_not_called()

    def test_unrelated_newer_generation_does_not_authorize_replacement(self) -> None:
        candidate = self.candidate()
        del candidate["previous_catalog_sha256"]
        relation = {"status": "diverged", "merge_base_commit": {"sha": "d" * 40}}
        with (
            patch.object(SYNC, "api", return_value=relation),
            self.assertRaisesRegex(SYNC.CatalogError, "not_descendant"),
        ):
            SYNC.lineage(
                self.baseline, candidate, "c" * 40, SYNC.checksum(encoded(candidate))
            )

    def test_exact_reviewed_predecessor_supports_a_squash_merge(self) -> None:
        candidate = self.candidate()
        with patch.object(SYNC, "api") as api:
            SYNC.lineage(
                self.baseline, candidate, "c" * 40, SYNC.checksum(encoded(candidate))
            )
        api.assert_not_called()

    def test_newer_installer_preimage_is_preserved(self) -> None:
        newer = encoded({**self.data, "catalog_generation": 99})
        self.catalog.write_bytes(newer)
        with self.assertRaisesRegex(SYNC.CatalogError, "preimage_changed"):
            self.apply(self.candidate())
        self.assertEqual(self.catalog.read_bytes(), newer)

    def test_operator_and_updater_cannot_hold_the_same_lock(self) -> None:
        with (
            SYNC.catalog_lock(self.state),
            self.assertRaises(BlockingIOError),
            SYNC.catalog_lock(self.state),
        ):
            self.fail("Second writer acquired the lock")

    def interrupted_write(self) -> bytes:
        """Interrupt after data replacement but before baseline persistence."""
        writer = SYNC.write_json

        def fail_baseline(path: Path, value: dict) -> None:
            if path == self.state:
                message = "simulated interruption"
                raise OSError(message)
            writer(path, value)

        candidate = self.candidate()
        with (
            patch.object(SYNC, "write_json", side_effect=fail_baseline),
            self.assertRaises(OSError),
        ):
            self.apply(candidate)
        return encoded(candidate)

    def test_process_restart_finishes_its_exact_pending_transaction(self) -> None:
        raw = self.interrupted_write()
        with SYNC.catalog_lock(self.state):
            SYNC.recover(self.catalog, self.state)
        self.assertEqual(self.catalog.read_bytes(), raw)
        self.assertEqual(
            json.loads(self.state.read_bytes())["catalog_sha256"], SYNC.checksum(raw)
        )
        self.assertFalse(self.state.with_suffix(".pending.json").exists())

    def test_recovery_does_not_overwrite_a_third_catalog(self) -> None:
        self.interrupted_write()
        newer = encoded({**self.data, "catalog_generation": 99})
        self.catalog.write_bytes(newer)
        with (
            SYNC.catalog_lock(self.state),
            self.assertRaisesRegex(SYNC.CatalogError, "preimage_changed"),
        ):
            SYNC.recover(self.catalog, self.state)
        self.assertEqual(self.catalog.read_bytes(), newer)

    def test_ci_identity_requires_exact_successful_workflow_repository_and_sha(
        self,
    ) -> None:
        valid = {
            "workflow_id": 123,
            "path": SYNC.WORKFLOW,
            "head_sha": "a" * 40,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "head_branch": "main",
            "repository": {"full_name": SYNC.REPOSITORY},
            "head_repository": {"full_name": SYNC.REPOSITORY},
        }
        SYNC.check_run(valid, "a" * 40, 123, main_only=True)
        for changes in (
            {"path": ".github/workflows/unrelated.yml"},
            {"head_sha": "b" * 40},
            {"conclusion": "failure"},
            {"status": "queued"},
            {"head_branch": "feature"},
            {"head_repository": {"full_name": "another/repository"}},
        ):
            with self.subTest(changes=changes), self.assertRaises(SYNC.CatalogError):
                SYNC.check_run({**valid, **changes}, "a" * 40, 123, main_only=True)

    def test_untrusted_origin_is_rejected_before_network_access(self) -> None:
        with (
            patch.object(SYNC.urllib.request, "build_opener") as opener,
            self.assertRaises(SYNC.CatalogError),
        ):
            SYNC.fetch("http://127.0.0.1:8123/api/states")
        opener.assert_not_called()

    def test_failed_cli_reports_private_autolog_at_both_boundaries(self) -> None:
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["catalog-sync", "install"]),
            redirect_stdout(output),
        ):
            self.assertEqual(SYNC.main(), 1)
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r["stage"] for r in records], ["start", "end"])
        self.assertEqual(records[0]["autolog"], records[1]["autolog"])
        path = Path(records[0]["autolog"])
        try:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(len(path.read_text().splitlines()), 2)
        finally:
            path.unlink()
