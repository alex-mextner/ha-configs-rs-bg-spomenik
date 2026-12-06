#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Bind full hosted audit evidence to actual visual catalog admission."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

REPOSITORY = "alex-mextner/ha-configs-rs-bg-spomenik"
AUDIT_WORKFLOW = ".github/workflows/fireplace-catalog-audit.yml"
MAX_BYTES = 4 * 1024**2
MAX_ARTIFACT_BYTES = 64 * 1024**2
MAX_BUNDLE_BYTES = 128 * 1024**2
MAX_PAGES = 4
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
LEGACY_OWNERS = frozenset(
    {
        "youtube-WEwmnDa2s9k",
        "youtube-q87NJ-696WM",
        "youtube-nHLrPFCkhN4",
    }
)
LEGACY_CACHES = {
    "local-fogforest-christmas-room-30m": (
        "b6001de7d9d7f9374bc19bd18c58e7a89573dd90afeb1dbb9d37be26df48ff39"
    ),
    "local-aframe-winter-house-90m": (
        "565f6a09ce6897c5f65a369e4ca8273db58a8a9db1e1f749ef979ddddc16a6f2"
    ),
}


def require(condition: object, message: str) -> None:
    """Reject missing proof instead of accepting a metadata approval claim."""
    if not condition:
        raise ValueError(message)


def module(path: Path, name: str) -> ModuleType:
    """Load only fixed source files from the trusted checkout."""
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


def digest(path: Path) -> str:
    """Hash bounded evidence bytes."""
    require(
        path.is_file() and not path.is_symlink(),
        "Evidence must be an actual regular file",
    )
    require(path.stat().st_size <= MAX_BYTES, "Evidence exceeds the 4 MiB budget")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path: Path) -> dict:
    """Read bounded JSON evidence."""
    digest(path)
    result = json.loads(path.read_text())
    require(isinstance(result, dict), "Evidence must be a JSON object")
    json.dumps(result, allow_nan=False)
    return result


def evidence_path(root: Path, relative: str) -> Path:
    """Keep review evidence inside the committed fireplace evidence tree."""
    require(
        isinstance(relative, str) and relative.startswith("docs/fireplace-media/"),
        "Evidence path is outside the reviewed tree",
    )
    path = root / relative
    require(
        path.resolve().is_relative_to((root / "docs/fireplace-media").resolve()),
        "Evidence path escapes the reviewed tree",
    )
    require(not path.is_symlink(), "Evidence path must not be a symlink")
    return path


def unique_file(root: Path, name: str) -> Path:
    """Require one actual immutable receipt, without silently choosing the newest."""
    matches = list(root.rglob(name))
    require(len(matches) == 1, "Missing or duplicate " + name)
    return matches[0]


def verify_visual(root: Path, bundle: Path, review: dict, duration: float) -> None:
    """Require a real full-source room review and primary capture provenance."""
    require(
        review.get("real_recording") is True
        and review.get("room_visible") is True
        and review.get("manual_media_review_complete") is True,
        "Actual capture and room review are incomplete",
    )
    require(
        review.get("manual_short_repeat_observed") is False,
        "Manual recurrence review is missing or rejects this recording",
    )
    require(
        isinstance(review.get("reviewer"), str) and bool(review["reviewer"].strip()),
        "Visual reviewer is missing",
    )
    stamp = datetime.fromisoformat(review["reviewed_at"])
    require(stamp.tzinfo is not None, "Review timestamp must have an explicit timezone")
    require(
        type(review.get("reviewed_duration_seconds")) in (int, float)
        and abs(review["reviewed_duration_seconds"] - duration) < 1,
        "Visual review does not cover the actual complete input",
    )
    provenance = review.get("primary_capture_evidence")
    require(
        isinstance(provenance, list) and bool(provenance),
        "Primary capture provenance is missing",
    )
    images = review.get("review_media")
    require(
        isinstance(images, list) and bool(images), "Actual reviewed images are missing"
    )
    first_receipt = min(bundle.rglob("audit/receipt.json"))
    first_page = read(first_receipt)
    room = first_page["results"][0]["room_review"]
    sheet = unique_file(first_receipt.parent / "review", room["contact_sheet"])
    full_room_sheet = False
    for image in images:
        require(isinstance(image, dict), "Invalid image evidence")
        path = evidence_path(root, image["path"])
        require(
            path.resolve().is_relative_to(bundle.resolve()),
            "Reviewed image is outside the actual audit bundle",
        )
        require(digest(path) == image["sha256"], "Reviewed image bytes differ")
        require(image.get("actually_viewed") is True, "Image was not actually reviewed")
        full_room_sheet |= (
            image.get("kind") == "full_source_room_contact_sheet"
            and path.resolve() == sheet.resolve()
        )
    require(
        full_room_sheet,
        "A publisher thumbnail or short prefix cannot admit a complete recording",
    )


def bundle_digest(bundle: Path) -> str:
    """Seal exact historical receipt and review-media bytes without restamping them."""
    rows = []
    total = 0
    for path in sorted(bundle.rglob("*")):
        if not path.is_file():
            continue
        require(
            path.resolve().is_relative_to(bundle.resolve()),
            "Evidence escapes its bundle",
        )
        total += path.stat().st_size
        require(total <= MAX_BUNDLE_BYTES, "Evidence bundle exceeds its budget")
        rows.append([path.relative_to(bundle).as_posix(), digest(path)])
    require(bool(rows), "Evidence bundle is empty")
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def compare_archive(bundle: Path, archive: Path) -> None:
    """Match committed evidence to actual hosted artifact bytes."""
    with zipfile.ZipFile(archive) as zipped:
        members = zipped.infolist()
        require(
            sum(item.file_size for item in members) <= MAX_BUNDLE_BYTES,
            "Hosted artifact expands beyond its budget",
        )
        for path in sorted(bundle.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(bundle).as_posix()
            matches = [
                item
                for item in members
                if item.filename == relative or item.filename.endswith("/" + relative)
            ]
            require(
                len(matches) == 1, "Hosted artifact evidence is missing or ambiguous"
            )
            member = matches[0]
            require(
                member.file_size == path.stat().st_size <= MAX_BYTES,
                "Hosted evidence length differs",
            )
            with zipped.open(member) as stream:
                actual = stream.read(MAX_BYTES + 1)
            require(
                hashlib.sha256(actual).hexdigest() == digest(path),
                "Evidence was not produced by the actual hosted run",
            )


def verify_origin(sync: ModuleType, pipeline: dict, review: dict, bundle: Path) -> None:
    """Bind admission to a successful source job and its actual artifact."""
    run_id = pipeline["run_id"]
    require(
        isinstance(run_id, str) and run_id.isdigit(), "Hosted audit run ID is invalid"
    )
    run = sync.api("actions/runs/" + run_id)
    require(
        run.get("path") == AUDIT_WORKFLOW
        and run.get("head_sha") == pipeline["source_sha"]
        and run.get("status") == "completed"
        and run.get("repository", {}).get("full_name") == REPOSITORY
        and run.get("head_repository", {}).get("full_name") == REPOSITORY,
        "Actual hosted audit run does not match the evidence",
    )
    jobs = sync.api("actions/runs/" + run_id + "/jobs?filter=latest&per_page=100")[
        "jobs"
    ]
    source_jobs = [
        job for job in jobs if job.get("name") == "audit (" + review["youtube_id"] + ")"
    ]
    require(
        len(source_jobs) == 1
        and source_jobs[0].get("status") == "completed"
        and source_jobs[0].get("conclusion") == "success",
        "This source's actual hosted audit job did not succeed",
    )
    name = "fireplace-catalog-audit-" + review["youtube_id"] + "-" + run_id
    artifacts = sync.api("actions/runs/" + run_id + "/artifacts?per_page=100")[
        "artifacts"
    ]
    found = [item for item in artifacts if item["name"] == name]
    require(
        len(found) == 1 and found[0].get("expired") is False,
        "Actual hosted evidence is missing or expired",
    )
    artifact = found[0]
    require(
        type(artifact["id"]) is int and artifact["id"] > 0,
        "Artifact identity is invalid",
    )
    require(
        0 < artifact["size_in_bytes"] <= MAX_ARTIFACT_BYTES,
        "Hosted artifact exceeds its budget",
    )
    checksum = artifact.get("digest")
    require(
        isinstance(checksum, str) and re.fullmatch(r"sha256:[a-f0-9]{64}", checksum),
        "Hosted artifact has no actual digest",
    )
    gh = shutil.which("gh")
    require(gh, "GitHub CLI is required to verify the actual artifact")
    with tempfile.TemporaryDirectory(prefix="fireplace-proof-") as temporary:
        archive = Path(temporary) / "proof.zip"
        with archive.open("wb") as stream:
            code = subprocess.run(  # noqa: S603 - fixed CLI and repository, no shell
                [
                    gh,
                    "api",
                    "repos/"
                    + REPOSITORY
                    + "/actions/artifacts/"
                    + str(artifact["id"])
                    + "/zip",
                ],
                stdout=stream,
                stderr=subprocess.PIPE,
                timeout=60,
                check=False,
            ).returncode
        require(code == 0, "Actual hosted artifact download failed")
        require(
            archive.stat().st_size == artifact["size_in_bytes"],
            "Hosted artifact length differs",
        )
        actual = hashlib.sha256(archive.read_bytes()).hexdigest()
        require("sha256:" + actual == checksum, "Hosted artifact digest differs")
        compare_archive(bundle, archive)


def preserve_historical_admission(root: Path, source: dict) -> None:
    """Retain exact reviewed history without claiming a fresh audit."""
    admission = source["admission"]
    path = evidence_path(root, admission["review_file"])
    require(
        digest(path) == admission["review_sha256"], "Historical visual decision changed"
    )
    review = read(path)
    bundle = evidence_path(root, review["evidence_bundle"])
    require(
        bundle_digest(bundle) == admission["bundle_sha256"],
        "Historical audit or viewed media changed",
    )


def verify_union(bundle: Path, review: dict) -> tuple[dict, dict]:
    """Recompute the union from every original coarse/native page and input binding."""
    pipeline = read(unique_file(bundle, "pipeline-receipt.json"))
    require(
        pipeline.get("schema") == "fireplace-catalog-audit/v1"
        and pipeline.get("status") == "requires_visual_admission"
        and pipeline.get("approved_for_catalog") is False
        and pipeline.get("coverage_complete") is True
        and pipeline.get("returncode") == 0,
        "Pipeline evidence is blocked, partial or rejected",
    )
    manifest_path = unique_file(bundle, "input-manifest.json")
    union_path = unique_file(bundle, "complete-coverage.json")
    require(
        digest(manifest_path)
        == pipeline["input_manifest_sha256"]
        == review["input_manifest_sha256"],
        "Actual input-manifest binding differs",
    )
    require(
        digest(union_path)
        == pipeline["union_sha256"]
        == review["complete_coverage_sha256"],
        "Actual union binding differs",
    )
    manifest = read(manifest_path)
    require(
        len(manifest.get("candidates", [])) == 1,
        "Admission must bind one complete recording",
    )
    candidate = manifest["candidates"][0]
    require(
        candidate["id"] == review["youtube_id"] == pipeline["candidate_id"],
        "Recording identity differs",
    )
    require(
        "source_range_seconds" not in candidate,
        "A prefix cannot approve the complete public upload",
    )
    require(
        candidate.get("url")
        == "https://www.youtube.com/watch?v=" + review["youtube_id"],
        "Original public source differs",
    )
    audits = sorted(bundle.rglob("audit/receipt.json"))
    natives = sorted(bundle.rglob("native/confirmation-receipt.json"))
    require(
        bool(audits) and len(audits) <= MAX_PAGES,
        "Missing or over-budget full audit pages",
    )
    merger = module(
        Path(__file__).with_name("merge_fireplace_pages.py"), "admission_pages"
    )
    union = merger.merge_receipts(audits, natives)
    stored = read(union_path)
    require(
        stored.get("coverage_complete") is True and union["coverage_complete"] is True,
        "Native coverage is incomplete",
    )
    for key in (
        "analysis_source_sha",
        "audit_script_sha256",
        "manifest_sha256",
        "confirmation_script_sha256",
        "validator_script_sha256",
        "pages",
        "results",
        "approved_for_catalog",
    ):
        require(
            stored.get(key) == union[key],
            "Stored union differs from the original native pages",
        )
    require(
        union["analysis_source_sha"] == pipeline["source_sha"],
        "Pipeline and analysis revisions differ",
    )
    require(
        all(page["run_id"] == pipeline["run_id"] for page in union["pages"]),
        "Pages come from another hosted run",
    )
    require(len(union["results"]) == 1, "Unexpected source set")
    result = union["results"][0]
    require(
        result["status"] == "awaiting_manual_capture_and_room_review",
        "Full native audit found a prohibited repeat",
    )
    return pipeline, result


def admitted_source(root: Path, review_path: Path, *, verify_hosted: bool) -> dict:
    """Build a new selectable source only from complete, bound and viewed evidence."""
    review = read(review_path)
    require(
        review.get("schema") == "fireplace-visual-admission/v1",
        "Unsupported visual admission schema",
    )
    ident = review.get("youtube_id")
    require(
        isinstance(ident, str) and VIDEO_ID.fullmatch(ident),
        "Invalid reviewed recording ID",
    )
    bundle = evidence_path(root, review["evidence_bundle"])
    pipeline, result = verify_union(bundle, review)
    duration = result["duration_seconds"]
    verify_visual(root, bundle, review, duration)
    sync = module(
        root / "scripts/host/ha_kodi_fireplace_catalog_sync.py", "admission_catalog"
    )
    if verify_hosted:
        verify_origin(sync, pipeline, review, bundle)
    relative = review_path.relative_to(root).as_posix()
    loops = {
        name: result["tracks"][track]["confirmed_shortest_lag_seconds"] or "none"
        for name, track in (
            ("video_loop_seconds", "video_analysis"),
            ("audio_loop_seconds", "audio_analysis"),
        )
    }
    source = {
        "id": "youtube-" + ident,
        "kind": "youtube",
        "youtube_id": ident,
        "source": "https://www.youtube.com/watch?v=" + ident,
        "content_id": "recording-" + ident,
        "title": review["title"],
        "duration_seconds": duration,
        "selectable": True,
        "themes": review["themes"],
        "tags": review.get("tags", []),
        "theme_evidence": [relative],
        "scene_family": review["scene_family"],
        "scene_family_evidence": [relative],
        "verification": {
            "status": "approved",
            "real_recording": True,
            "room_visible": True,
            **loops,
            "reviewed_at": review["reviewed_at"],
            "evidence": [
                relative,
                review["evidence_bundle"] + "/complete-coverage.json",
            ],
            "limitations": (
                "Full native proposal coverage and actual capture/room review. "
                "Retimed or layered edits cannot be mathematically excluded."
            ),
        },
        "admission": {
            "review_file": relative,
            "review_sha256": digest(review_path),
            "bundle_sha256": bundle_digest(bundle),
            "audit_run_id": pipeline["run_id"],
            "analysis_source_sha": pipeline["source_sha"],
            "evidence": [relative],
        },
    }
    sync.validate_selected(source)
    sync.validate_addition(source)
    return source


def known_previous(root: Path, previous: Path | None, source_sha: str | None) -> dict:
    """Accept historical exemptions only from actual successful main catalog CI."""
    if previous is None:
        return {}
    require(
        isinstance(source_sha, str) and re.fullmatch(r"[a-f0-9]{40}", source_sha),
        "Previous release revision is missing",
    )
    raw = previous.read_bytes()
    old = read(previous)
    selected = {row["id"]: row for row in old["sources"] if row.get("selectable")}
    if all(ident in LEGACY_OWNERS or ident in LEGACY_CACHES for ident in selected):
        return selected
    sync = module(
        root / "scripts/host/ha_kodi_fireplace_catalog_sync.py", "previous_catalog"
    )
    require(
        raw == sync.fetch(sync.RAW_ROOT + "/" + source_sha + "/" + sync.CATALOG_PATH),
        "Previous catalog differs from immutable source",
    )
    workflow_id = sync.trusted_workflow_id()
    runs = sync.api(
        "actions/workflows/"
        + str(workflow_id)
        + "/runs?event=push&status=success&per_page=10&head_sha="
        + source_sha
    )["workflow_runs"]
    for run in runs:
        try:
            sync.check_run(run, source_sha, workflow_id, main_only=True)
        except ValueError:
            continue
        return selected
    message = "Previous catalog has no successful main release validation"
    raise ValueError(message)


def verify_catalog(
    root: Path, data: dict, *, verify_hosted: bool, previous: dict | None = None
) -> dict:
    """Retain approved exact history; every new or changed source needs full proof."""
    sync = module(
        root / "scripts/host/ha_kodi_fireplace_catalog_sync.py", "release_catalog"
    )
    sync.validate_catalog(data)
    selected = [source for source in data["sources"] if source.get("selectable")]
    new, retained = [], []
    previous = previous or {}
    for source in selected:
        ident = source["id"]
        if ident in LEGACY_OWNERS:
            require(
                source.get("selection", {}).get("basis") == "user_selected",
                "Legacy owner choice was relabeled as a machine approval",
            )
        elif ident in LEGACY_CACHES:
            require(
                source.get("sha256") == LEGACY_CACHES[ident],
                "Legacy cache bytes changed without coordinated media admission",
            )
        elif source == previous.get(ident):
            preserve_historical_admission(root, source)
            retained.append(ident)
        else:
            path = evidence_path(root, source.get("admission", {})["review_file"])
            require(
                source == admitted_source(root, path, verify_hosted=verify_hosted),
                "Catalog claims differ from actual reviewed audit evidence",
            )
            new.append(ident)
    return {
        "source_count": len(data["sources"]),
        "selectable_recordings": len({x["content_id"] for x in selected}),
        "selectable_scene_families": len({x["scene_family"] for x in selected}),
        "new_audited_recording_ids": new,
        "retained_audited_recording_ids": retained,
        "owner_exception_ids": sorted(
            x["id"] for x in selected if x["id"] in LEGACY_OWNERS
        ),
    }


def propose(
    root: Path, catalog: dict, raw: bytes, *, verify_hosted: bool
) -> tuple[dict, list[str]]:
    """Build catalog growth from visual decisions already reviewed in git."""
    registry = read(root / "scripts/ci/fireplace-visual-admissions.json")
    require(
        registry.get("version") == 1 and isinstance(registry.get("reviews"), list),
        "Invalid visual admission registry",
    )
    known = {source["id"]: index for index, source in enumerate(catalog["sources"])}
    additions = []
    for relative in registry["reviews"]:
        path = evidence_path(root, relative)
        review = read(path)
        ident = "youtube-" + review["youtube_id"]
        position = known.get(ident)
        if position is not None and catalog["sources"][position].get("selectable"):
            continue
        source = admitted_source(root, path, verify_hosted=verify_hosted)
        if position is None:
            known[ident] = len(catalog["sources"])
            catalog["sources"].append(source)
        else:
            previous = {"sources": [catalog["sources"][position]]}
            sync = module(
                root / "scripts/host/ha_kodi_fireplace_catalog_sync.py",
                "promote_catalog",
            )
            sync.preserve_installed(previous, {"sources": [source]})
            catalog["sources"][position] = source
        additions.append(ident)
    if additions:
        catalog["catalog_generation"] += 1
        catalog["previous_catalog_sha256"] = hashlib.sha256(raw).hexdigest()
    return catalog, additions


def main() -> int:
    """Produce data artifacts and print the private log at both boundaries."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify", "propose"))
    parser.add_argument("--root", type=Path, default=Path(__file__).parents[2])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--previous-catalog", type=Path)
    parser.add_argument("--previous-sha")
    args = parser.parse_args()
    descriptor, log_path = tempfile.mkstemp(
        prefix="fireplace-catalog-admission-", suffix=".log"
    )
    with os.fdopen(descriptor, "w") as stream:

        def emit(value: dict) -> None:
            value["autolog"] = log_path
            line = json.dumps(value, ensure_ascii=False) + "\n"
            stream.write(line)
            stream.flush()
            sys.stdout.write(line)
            sys.stdout.flush()

        emit({"stage": "start", "action": args.action})
        code = 0
        try:
            root = args.root.resolve()
            catalog_path = root / "scripts/host/kodi_fireplaces.json"
            raw = catalog_path.read_bytes()
            catalog = read(catalog_path)
            previous = known_previous(root, args.previous_catalog, args.previous_sha)
            added = []
            if args.action == "propose":
                catalog, added = propose(root, catalog, raw, verify_hosted=True)
            summary = verify_catalog(
                root, catalog, verify_hosted=True, previous=previous
            )
            args.output.mkdir(parents=True, exist_ok=True)
            output = args.output / "kodi_fireplaces.json"
            encoded = (
                (json.dumps(catalog, ensure_ascii=False, indent=2) + "\n").encode()
                if added
                else raw
            )
            output.write_bytes(encoded)
            receipt = {
                "schema": "fireplace-catalog-release/v1",
                "source_sha": os.environ.get("GITHUB_SHA"),
                "run_id": os.environ.get("GITHUB_RUN_ID"),
                "catalog_sha256": digest(output),
                "catalog_generation": catalog["catalog_generation"],
                "added_recording_ids": added,
                "requires_normal_review_and_merge": bool(added),
                **summary,
            }
            (args.output / "catalog-release-receipt.json").write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
            )
            outcome = {"stage": "complete", **receipt}
        except (OSError, ValueError, KeyError, TypeError) as error:
            code = 1
            outcome = {
                "stage": "failed",
                "error_class": type(error).__name__,
                "reason": str(error),
            }
        emit({**outcome, "returncode": code})
    return code


if __name__ == "__main__":
    raise SystemExit(main())
