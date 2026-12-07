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
TIMELINE_TOLERANCE_SECONDS = 1
MATCH_SECONDS = 8
TIMESTAMP_ROUNDING_SECONDS = 0.00001
COARSE_STATUSES = {
    "requires_native_confirmation",
    "awaiting_manual_capture_and_room_review",
    "awaiting_remaining_lag_pages",
}


def require(condition: object, message: str) -> None:
    """Reject incomplete evidence instead of interpreting a missing field as safe."""
    if not condition:
        raise ValueError(message)


def finite_number(value: Any, name: str) -> float:
    """Reject malformed JSON numbers without overflow or implicit coercion."""
    require(type(value) in (int, float), "Invalid " + name)
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError("Invalid " + name) from exc
    require(math.isfinite(number), "Invalid " + name)
    return number


def script_digest(filename: str) -> str:
    """Bind a receipt to the actual sibling script being used for validation."""
    return hashlib.sha256(Path(__file__).with_name(filename).read_bytes()).hexdigest()


def validate_source(source: dict[str, Any]) -> float:
    """Use one allowlist and completeness contract before native work or union."""
    require(source.get("status") in COARSE_STATUSES, "Incomplete audit")
    require(
        source.get("manual_review_media_complete") is True,
        "Required review media is incomplete",
    )
    duration = finite_number(
        source.get("source", {}).get("duration_seconds"), "source duration"
    )
    require(duration > 0, "Invalid source duration")
    for track in TRACKS:
        scan = source.get(track, {})
        require(isinstance(scan, dict), "Invalid signal analysis")
        index = scan.get("lag_page_index")
        require(type(index) is int and index >= 0, "Invalid bounded page index")
        validate_scan(scan, index, duration)
    return duration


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
        isinstance(coarse.get("run_id"), str)
        and bool(coarse["run_id"])
        and coarse["run_id"] == native.get("run_id"),
        "Audit and native CI run differ",
    )
    require(
        native.get("runner_environment") == "github-hosted",
        "A genuine hosted native check is required",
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
    fields.extend([native.get("script_sha256"), native.get("validator_script_sha256")])
    require(
        all(isinstance(value, str) and value for value in fields),
        "Missing code or manifest identity",
    )
    for digest, filename in [
        (coarse.get("script_sha256"), "audit_fireplace_media.py"),
        (native.get("script_sha256"), "confirm_fireplace_pairs.py"),
        (coarse.get("validator_script_sha256"), "merge_fireplace_pages.py"),
        (native.get("validator_script_sha256"), "merge_fireplace_pages.py"),
    ]:
        require(digest == script_digest(filename), "Stale proposer or validator script")
    return fields


def validate_match(match: dict[str, Any], rate: float, duration: float) -> int:
    """Bound every native decode position before padding, seeking or arithmetic."""
    require(isinstance(match, dict), "Invalid match")
    first = finite_number(match.get("first_start_seconds"), "first match timestamp")
    second = finite_number(match.get("second_start_seconds"), "second match timestamp")
    lag = finite_number(match.get("lag_seconds"), "match lag")
    require(0 <= first < second, "Invalid match order")
    require(0 < lag <= duration, "Invalid match lag")
    require(
        second + MATCH_SECONDS <= duration + TIMESTAMP_ROUNDING_SECONDS,
        "Match exceeds the inspected timeline",
    )
    require(
        abs(second - first - lag) <= TIMESTAMP_ROUNDING_SECONDS,
        "Match timestamps disagree with the declared lag",
    )
    return round(finite_number(lag * rate, "match sample offset"))


def validate_scan(scan: dict[str, Any], index: int, duration: float) -> None:
    """Require the exact slice of the complete deterministic proposal list."""
    require(isinstance(scan, dict), "Invalid signal analysis")
    duration = finite_number(duration, "source duration")
    require(duration > 0, "Invalid source duration")
    require(type(index) is int and index >= 0, "Invalid bounded page index")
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
    timeline = finite_number(scan.get("full_timeline_seconds"), "track timeline")
    require(
        abs(timeline - duration) < TIMELINE_TOLERANCE_SECONDS, "Incomplete timeline"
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
    rate = finite_number(scan.get("sample_rate"), "sampling rate")
    require(rate > 0, "Invalid sampling rate")
    samples = scan.get("samples")
    require(type(samples) is int and samples > 0, "Invalid sample count")
    require(
        abs(samples / rate - timeline) < TIMESTAMP_ROUNDING_SECONDS,
        "Sample count and timeline differ",
    )
    matches = scan.get("matches", [])
    require(isinstance(matches, list), "Invalid matches")
    matched = [validate_match(item, rate, duration) for item in matches]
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
    duration = validate_source(first)
    result = {
        "id": first["id"],
        "provenance": first["provenance"],
        "duration_seconds": duration,
        "approved_for_catalog": False,
        "tracks": {},
    }
    for _, coarse, native in pages:
        validate_source(coarse)
        require(
            native.get("proposer_binding_verified") is True,
            "Native proposer binding is not verified",
        )
        require(
            native.get("status")
            in {
                "coarse_hits_not_confirmed",
                "confirmed_short_repeat",
                "confirmed_long_repeat",
                "awaiting_remaining_lag_pages",
            },
            "Incomplete native result",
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
        "validator_script_sha256": binding[4],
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
            result = merge_receipts(args.audit_page, args.native_page)
            with args.output.open("x") as stream:
                stream.write(json.dumps(result, indent=2, allow_nan=False) + "\n")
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
