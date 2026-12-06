#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Turn bounded discovery history into actual audit work, never playback approval."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
MAX_BYTES = 2 * 1024**2
MAX_AUDITS = 2
MAX_DURATION = 24 * 3600


def ambient_module() -> ModuleType:
    """Reuse the household discovery fairness rule."""
    path = Path(__file__).parents[1] / "host/ha_host_ambient_media.py"
    spec = importlib.util.spec_from_file_location("catalog_ambient", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def queued_candidate(row: dict) -> dict | None:
    """Keep metadata unknowns and human rejection out of runnable complete audits."""
    ident = row.get("youtube_id")
    verification = row.get("verification", {})
    duration = row.get("duration_seconds")
    if not isinstance(ident, str) or not VIDEO_ID.fullmatch(ident):
        return None
    if row.get("selectable") is not False or not isinstance(verification, dict):
        return None
    if verification.get("status") != "candidate":
        return None
    reasons = row.get("reasons", [])
    if not isinstance(reasons, list) or "creator_ai_disclosure" in reasons:
        return None
    if type(duration) not in (int, float) or not 0 < duration <= MAX_DURATION:
        return None
    return {
        "id": ident,
        "url": "https://www.youtube.com/watch?v=" + ident,
        "title": row.get("title") or ident,
        "duration_seconds": duration,
        "fire_roi": [0, 0, 1, 1],
        "provenance_status": "candidate",
        "capture_evidence": ["https://www.youtube.com/watch?v=" + ident],
        "discovery_origin": row.get("discovery_origin"),
        "metadata_checked_at": row.get("metadata_checked_at"),
        "notes": (
            "Automatic full-scene sampling region includes the whole image. "
            "Actual fire visibility, camera provenance, themes and full review "
            "remain mandatory after native analysis. Metadata grants no approval."
        ),
    }


def discovered_candidates(queue: dict, known: set[str]) -> list[dict]:
    """Read unique eligible queue rows while retaining the input unchanged."""
    rows = queue.get("candidates", [])
    if queue.get("version", 1) != 1 or not isinstance(rows, list):
        message = "Unsupported discovery history; preserve it unchanged"
        raise ValueError(message)
    counts = Counter(row.get("youtube_id") for row in rows if isinstance(row, dict))
    found = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        candidate = queued_candidate(row)
        if candidate and counts[candidate["id"]] == 1 and candidate["id"] not in known:
            found.append(candidate)
    return found


def rotate_group(rows: list[dict], turn: int) -> list[dict]:
    """Advance a bounded group's starting position without rewriting history."""
    if not rows:
        return []
    offset = turn % len(rows)
    return [{"id": row["id"]} for row in rows[offset:] + rows[:offset]]


def choose_ids(
    groups: list[list[dict]], known: set[str], requested: list[str] | None, turn: int
) -> list[str]:
    """Keep manual nominations inside runnable intake and otherwise share fairness."""
    if requested:
        ids = list(dict.fromkeys(requested))
        available = {row["id"] for group in groups for row in group}
        if len(ids) > MAX_AUDITS or not set(ids) <= available:
            message = "Requested ID is not in the current runnable intake"
            raise ValueError(message)
        return ids
    chosen = ambient_module().select_unseen(
        [rotate_group(group, turn) for group in groups],
        known,
        limit=MAX_AUDITS,
        cursor=turn % len(groups),
    )
    return [row["id"] for row in chosen]


def prepare(
    queue: dict,
    intake: dict,
    catalog: dict,
    *,
    requested: list[str] | None = None,
    turn: int = 0,
) -> dict:
    """Send actual queue rows and curated leads to the same bounded audit."""
    known = {
        source["youtube_id"]
        for source in catalog["sources"]
        if source.get("youtube_id")
    }
    discovered = discovered_candidates(queue, known)
    curated = [dict(row) for row in intake["candidates"] if row["id"] not in known]
    # Source-specific reviewed ROIs replace the same ID's automatic full frame.
    by_id = {row["id"]: row for row in [*discovered, *curated]}
    ids = choose_ids([discovered, curated], known, requested, turn)
    return {
        "schema_version": 1,
        "candidates": [by_id[ident] for ident in ids],
        "selection": {
            "discovery_rows": len(queue.get("candidates", [])),
            "runnable_discovery_rows": len(discovered),
            "curated_rows": len(curated),
            "selected_ids": ids,
            "maximum_audits": MAX_AUDITS,
            "metadata_grants_approval": False,
        },
    }


def read(path: Path) -> dict:
    """Read bounded JSON inputs from the fixed checkout or immutable queue snapshot."""
    if path.stat().st_size > MAX_BYTES:
        message = "Discovery history exceeds the 2 MiB input budget"
        raise ValueError(message)
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        message = "Input must be a JSON object"
        raise TypeError(message)
    return data


def main() -> int:
    """Preserve an observable selection receipt and private start/end autolog."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("queue", "intake", "catalog", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--requested", action="append")
    parser.add_argument(
        "--turn", type=int, default=datetime.now(UTC).date().toordinal() // 7
    )
    args = parser.parse_args()
    descriptor, log_path = tempfile.mkstemp(
        prefix="fireplace-audit-selection-", suffix=".log"
    )
    with os.fdopen(descriptor, "w") as stream:

        def emit(value: dict) -> None:
            value["autolog"] = log_path
            line = json.dumps(value, ensure_ascii=False) + "\n"
            stream.write(line)
            stream.flush()
            sys.stdout.write(line)
            sys.stdout.flush()

        emit({"stage": "start"})
        code = 0
        try:
            result = prepare(
                read(args.queue),
                read(args.intake),
                read(args.catalog),
                requested=args.requested,
                turn=args.turn,
            )
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n"
            )
            args.output.chmod(0o600)
            outcome = {"stage": "complete", **result["selection"]}
        except (OSError, ValueError, KeyError, TypeError) as error:
            code = 1
            outcome = {"stage": "failed", "error_class": type(error).__name__}
        emit({**outcome, "returncode": code})
    return code


if __name__ == "__main__":
    raise SystemExit(main())
