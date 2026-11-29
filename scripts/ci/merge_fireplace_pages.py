#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Join bounded lag pages with matching inputs and complete native checks."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PAGE_SIZE = 64
THREADS = 2
MEDIA_BYTES = 2 * 1024**3
AUDIT_SECONDS = 1500
NATIVE_SECONDS = 1200
MAX_RECEIPT_BYTES = 4 * 1024**2
TRACKS = ("video_analysis", "audio_analysis")
MIN_REPEAT_SECONDS = 3600

COARSE_PROPOSAL_THRESHOLD = 0.4


def require(condition: object, message: str) -> None:
    """Reject incomplete evidence instead of interpreting a missing field as safe."""
    if not condition:
        raise ValueError(message)


def read_receipt(path: Path) -> tuple[dict[str, Any], str]:
    """Read bounded JSON and retain the checksum of its exact original bytes."""
    require(path.stat().st_size <= MAX_RECEIPT_BYTES, "Receipt exceeds 4 MiB")
    raw = path.read_bytes()
    value = json.loads(raw)
    require(isinstance(value, dict), "Receipt must be an object")
    return value, hashlib.sha256(raw).hexdigest()


def result_map(receipt: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Reject duplicate or absent source records before matching pages."""
    values = receipt.get("results", [])
    require(isinstance(values, list) and bool(values), "Receipt has no source results")
    result = {item["id"]: item for item in values}
    require(len(result) == len(values), "Duplicate source ID")
    return result


def validate_pair(coarse: dict[str, Any], native: dict[str, Any], digest: str) -> None:
    """Bind a native receipt to the exact coarse page and unchanged source manifest."""
    require(
        native.get("prior_receipt_sha256") == digest,
        "Native receipt binds a different coarse page",
    )
    require(
        coarse.get("runner_environment") == "github-hosted",
        "A genuine hosted audit is required",
    )
    require(
        coarse.get("analysis_source_sha") == native.get("analysis_source_sha"),
        "Analysis source differs",
    )
    require(
        coarse.get("manifest_sha256") == native.get("input_manifest_sha256"),
        "Input manifest differs",
    )
    require(
        coarse.get("run_id") == native.get("run_id"), "Audit and native CI run differ"
    )
    require(
        coarse.get("automatically_approved") is False
        and native.get("approved_for_catalog") is False,
        "Unexpected automatic approval",
    )
    for receipt in [coarse, native]:
        limits = receipt.get("limits", {})
        require(
            limits.get("threads") == THREADS
            and limits.get("work_bytes") == MEDIA_BYTES,
            "Resource limits differ",
        )
    require(
        coarse["limits"].get("script_wall_seconds") == AUDIT_SECONDS,
        "Audit time limit differs",
    )
    require(
        native["limits"].get("wall_seconds") == NATIVE_SECONDS,
        "Native time limit differs",
    )
    sources, confirmations = result_map(coarse), result_map(native)
    require(sources.keys() == confirmations.keys(), "Native source set differs")
    expected = [
        f
        for item in coarse["results"]
        for f in item["provenance"].get("input_files", [])
    ]
    require(
        bool(expected) and native.get("input_files") == expected,
        "Native input bytes differ",
    )


def root_binding(coarse: dict[str, Any], native: dict[str, Any]) -> list[Any]:
    """Keep code and manifest identity identical across independently run pages."""
    fields = [
        coarse.get(key)
        for key in ["analysis_source_sha", "script_sha256", "manifest_sha256"]
    ]
    fields.append(native.get("script_sha256"))
    require(
        all(isinstance(value, str) and value for value in fields),
        "Missing code or manifest identity",
    )
    return fields


def validate_scan(scan: dict[str, Any], index: int, duration: float) -> None:
    """Require the exact slice of the complete deterministic proposal list."""
    require(
        scan.get("status") in ["repeat_detected", "no_repeat_detected"],
        "Incomplete signal analysis",
    )
    require(
        scan.get("threshold") == COARSE_PROPOSAL_THRESHOLD
        and scan.get("decision_role")
        == "proposal_only; native confirmation and manual review required",
        "Unsupported or stale proposer contract",
    )
    require(scan.get("matches_truncated") is False, "Truncated coarse matches")
    require(
        abs(scan.get("full_timeline_seconds", 0) - duration) < 1, "Incomplete timeline"
    )
    ranked = scan.get("candidate_lags_samples", [])
    require(
        isinstance(ranked, list)
        and all(type(lag) is int and lag > 0 for lag in ranked),
        "Invalid proposal lags",
    )
    require(len(ranked) == len(set(ranked)), "Duplicate proposal lag")
    expected = ranked[index * PAGE_SIZE : (index + 1) * PAGE_SIZE]
    count = max(1, math.ceil(len(ranked) / PAGE_SIZE))
    require(
        scan.get("lag_page_index") == index and scan.get("lag_page_size") == PAGE_SIZE,
        "Page index or budget differs",
    )
    require(scan.get("lag_page_count") == count, "Page count differs")
    require(
        scan.get("candidate_lags_proposed") == len(ranked), "Proposal count differs"
    )
    require(
        scan.get("checked_lags_samples") == expected, "Missing or reordered checked lag"
    )
    require(
        scan.get("candidate_lags_checked") == len(expected), "Checked lag count differs"
    )
    require(
        scan.get("lag_search_limited") == (len(expected) < len(ranked)),
        "Page coverage claim differs",
    )
    rate = scan.get("sample_rate", 0)
    require(
        isinstance(rate, (int, float)) and math.isfinite(rate) and rate > 0,
        "Invalid sampling rate",
    )
    matches = scan.get("matches", [])
    require(isinstance(matches, list), "Invalid matches")
    matched = [round(item["lag_seconds"] * rate) for item in matches]
    require(
        len(matched) == len(set(matched)) and set(matched) <= set(expected),
        "Match outside checked page",
    )


def validate_native(
    scan: dict[str, Any], native: dict[str, Any]
) -> list[dict[str, Any]]:
    """Require one completed native check for each exact coarse proposal."""
    matches, checks = scan["matches"], native.get("checks", [])
    require(
        native.get("coarse_list_may_be_truncated") is False,
        "Truncated native proposals",
    )
    require(
        native.get("coarse_proposals") == len(matches), "Native proposal count differs"
    )
    require(
        isinstance(checks, list) and len(checks) == len(matches),
        "Missing or extra native check",
    )
    require(
        [item.get("coarse") for item in checks] == matches,
        "Native check refers to a different proposal",
    )
    for item in checks:
        require(type(item.get("confirmed")) is bool, "Native outcome is unknown")
        lag = item.get("refined_lag_seconds")
        require(
            isinstance(lag, (int, float)) and math.isfinite(lag) and lag > 0,
            "Invalid native lag",
        )
    return checks


def merge_track(
    pages: list[tuple[int, dict[str, Any], dict[str, Any]]], track: str, duration: float
) -> dict[str, Any]:
    """Collect exactly one native result per proposed lag in one complete track."""
    checks = []
    base = pages[0][1][track]
    keys = [
        "candidate_lags_samples",
        "samples",
        "sample_rate",
        "threshold",
        "minimum_matched_sequence_seconds",
        "full_timeline_seconds",
    ]
    for index, coarse, native in pages:
        scan = coarse[track]
        require(
            all(scan.get(key) == base.get(key) for key in keys),
            "Proposal list or analysis settings differ",
        )
        validate_scan(scan, index, duration)
        checks.extend(validate_native(scan, native["tracks"][track]))
    lags = [item["refined_lag_seconds"] for item in checks if item["confirmed"]]
    return {
        "candidate_lags_proposed": len(base["candidate_lags_samples"]),
        "candidate_lags_checked": sum(
            c[track]["candidate_lags_checked"] for _, c, _ in pages
        ),
        "lag_search_limited": False,
        "page_size_limit": PAGE_SIZE,
        "native_checks": checks,
        "confirmed_shortest_lag_seconds": min(lags, default=None),
        "confirmed_prohibited_shortest_lag_seconds": min(
            (lag for lag in lags if lag < MIN_REPEAT_SECONDS), default=None
        ),
    }


def merge_source(
    pages: list[tuple[int, dict[str, Any], dict[str, Any]]],
) -> dict[str, Any]:
    """Combine all tracks while retaining observed repeats and manual-review status."""
    first = pages[0][1]
    duration = first["source"]["duration_seconds"]
    require(math.isfinite(duration) and duration > 0, "Invalid duration")
    result = {
        "id": first["id"],
        "provenance": first["provenance"],
        "duration_seconds": duration,
        "approved_for_catalog": False,
        "tracks": {},
    }
    for _, coarse, native in pages:
        require(
            coarse.get("status") not in ["blocked", "incomplete_analysis"],
            "Incomplete audit",
        )
        require(
            coarse["provenance"] == first["provenance"],
            "Source bytes, range or ROI differ",
        )
        require(
            coarse["source"]["duration_seconds"] == duration, "Source duration differs"
        )
        require(
            native.get("input_binding_verified") is True,
            "Native input binding is not verified",
        )
    result["tracks"] = {track: merge_track(pages, track, duration) for track in TRACKS}
    prohibited = any(
        track["confirmed_prohibited_shortest_lag_seconds"] is not None
        for track in result["tracks"].values()
    )
    result["status"] = (
        "confirmed_short_repeat"
        if prohibited
        else "awaiting_manual_capture_and_room_review"
    )
    return result


def merge_receipts(audit_paths: list[Path], native_paths: list[Path]) -> dict[str, Any]:
    """Reject missing, duplicated or mismatched pages instead of waiving a cap."""
    require(
        bool(audit_paths) and len(audit_paths) == len(native_paths),
        "Audit/native page count differs",
    )
    native = {}
    for path in native_paths:
        item, digest = read_receipt(path)
        prior = item.get("prior_receipt_sha256")
        require(
            isinstance(prior, str) and prior not in native,
            "Duplicate or missing native binding",
        )
        native[prior] = (item, digest)
    pages, records, binding = [], [], None
    for path in audit_paths:
        coarse, digest = read_receipt(path)
        require(digest in native, "Missing native page")
        confirmation, native_digest = native.pop(digest)
        validate_pair(coarse, confirmation, digest)
        current = root_binding(coarse, confirmation)
        if binding is None:
            binding = current
        require(current == binding, "Code or manifest differs across pages")
        index = coarse.get("lag_page_index")
        require(type(index) is int and index >= 0, "Invalid lag page")
        pages.append((index, coarse, confirmation))
        records.append(
            {
                "page_index": index,
                "audit_sha256": digest,
                "native_sha256": native_digest,
                "run_id": coarse["run_id"],
            }
        )
    pages.sort(key=lambda item: item[0])
    indices = [item[0] for item in pages]
    require(len(indices) == len(set(indices)), "Duplicate lag page")
    first_sources = result_map(pages[0][1])
    required_pages = max(
        source[track]["lag_page_count"]
        for source in first_sources.values()
        for track in TRACKS
    )
    require(
        indices == list(range(required_pages)), "Missing, duplicate or unexpected page"
    )
    ids = first_sources.keys()
    require(
        all(result_map(c).keys() == ids for _, c, _ in pages),
        "Source set differs across pages",
    )
    results = [
        merge_source(
            [
                (index, result_map(c)[ident], result_map(n)[ident])
                for index, c, n in pages
            ]
        )
        for ident in ids
    ]
    return {
        "created_at": datetime.now(UTC).isoformat(),
        "analysis_source_sha": binding[0],
        "audit_script_sha256": binding[1],
        "manifest_sha256": binding[2],
        "confirmation_script_sha256": binding[3],
        "coverage_complete": True,
        "approved_for_catalog": False,
        "pages": sorted(records, key=lambda item: item["page_index"]),
        "results": results,
        "limitations": [
            (
                "Complete coverage means all proposed lags were checked; edited, "
                "retimed or layered repeats are not mathematically excluded."
            ),
            (
                "Capture provenance, room appearance and native waveform/frame "
                "review remain separate manual requirements."
            ),
        ],
    }


def emit(message: str) -> None:
    """Keep progress visible without requiring manual log redirection."""
    sys.stdout.write(message + "\n")
    sys.stdout.flush()


def main() -> int:
    """Write a reviewable union and a private automatic diagnostic log."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit-page", type=Path, action="append", required=True)
    parser.add_argument("--native-page", type=Path, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    descriptor, name = tempfile.mkstemp(
        prefix="fireplace-page-union-", suffix=".log", dir="/tmp"
    )
    with os.fdopen(descriptor, "w") as log:
        emit("Log: " + name)
        log.write(datetime.now(UTC).isoformat() + " union started\n")
        try:
            require(
                not args.output.exists(),
                "Refuse to replace an existing coverage receipt",
            )
            result = merge_receipts(args.audit_page, args.native_page)
            args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
            message = (
                f"Complete coverage from {len(result['pages'])} bounded pages; "
                "manual review remains required."
            )
            emit(message)
            log.write(message + "\n")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            message = "Coverage union rejected: " + type(exc).__name__ + ": " + str(exc)
            emit(message)
            log.write(message + "\n")
            return 1
        finally:
            emit("Log complete: " + name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
