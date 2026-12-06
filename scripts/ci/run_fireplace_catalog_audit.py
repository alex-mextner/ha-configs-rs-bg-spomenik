#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Run public acquisition, complete coarse/native pages and review evidence in CI."""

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
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
MAX_PAGES = 4
REGION_COMPONENTS = 4
MAX_SOURCE_BYTES = 900 * 1024**2


def digest(path: Path) -> str:
    """Hash actual immutable input bytes without loading the media in memory."""
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024**2), b""):
            result.update(block)
    return result.hexdigest()


def save(path: Path, value: dict) -> None:
    """Retain a bounded readable receipt."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    path.chmod(0o600)


def validate_region(roi: object) -> None:
    """Require a finite positive fire region wholly inside the original frame."""
    if not isinstance(roi, list) or len(roi) != REGION_COMPONENTS:
        msg = "A reviewed fire region is required"
        raise ValueError(msg)
    if any(type(v) not in (int, float) or not 0 <= v <= 1 for v in roi):
        msg = "Invalid fire region"
        raise ValueError(msg)
    if roi[2] <= 0 or roi[3] <= 0 or roi[0] + roi[2] > 1 or roi[1] + roi[3] > 1:
        msg = "Fire region exceeds the frame"
        raise ValueError(msg)


def selected_candidate(manifest: dict, ident: str) -> dict:
    """Admit only a fixed public YouTube ID and a complete bounded analysis request."""
    if not VIDEO_ID.fullmatch(ident):
        msg = "Invalid candidate identity"
        raise ValueError(msg)
    matches = [x for x in manifest.get("candidates", []) if x.get("id") == ident]
    if len(matches) != 1:
        msg = "Candidate is missing or duplicated"
        raise ValueError(msg)
    item = matches[0]
    if any(
        key in item for key in ("input_files", "input_metadata", "source_range_seconds")
    ):
        message = "Public intake requires a complete original recording"
        raise ValueError(message)
    if item.get("url") != "https://www.youtube.com/watch?v=" + ident:
        msg = "Only the fixed public watch URL is supported"
        raise ValueError(msg)
    duration = item.get("duration_seconds")
    if type(duration) not in (int, float) or not 0 < duration <= 24 * 3600:
        msg = "Complete source duration is required"
        raise ValueError(msg)
    validate_region(item.get("fire_roi"))
    if item.get("provenance_status") != "candidate":
        msg = "Intake must not claim automatic approval"
        raise ValueError(msg)
    return dict(item)


def load_sibling(name: str) -> ModuleType:
    """Use the same released proposer and native checker as existing caches."""
    path = Path(__file__).with_name(name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def prepare_input(candidate: dict, root: Path) -> Path:
    """Download once normally; a provider denial stays blocked and retryable."""
    audit = load_sibling("audit_fireplace_media")
    acquisition = root / "acquisition"
    work = acquisition / "work" / candidate["id"]
    work.mkdir(parents=True)
    for folder in ("logs", "review"):
        (acquisition / folder).mkdir()
    audit.CONTEXT.log_dir = acquisition / "logs"
    audit.CONTEXT.deadline = time.monotonic() + 480
    source, metadata = audit.obtain_source(candidate, work, acquisition)
    if source.stat().st_size > MAX_SOURCE_BYTES:
        msg = "Public input exceeds the unchanged 900 MiB budget"
        raise ValueError(msg)
    inputs = root / "inputs"
    inputs.mkdir()
    target = inputs / ("source" + source.suffix)
    source.rename(target)
    binding = {
        "filename": target.name,
        "bytes": target.stat().st_size,
        "sha256": digest(target),
    }
    # One unchanged audiovisual container supplies its own video and audio tracks.
    # The existing private-input seam accepts two bindings and maps 0:v + 1:a.
    candidate["input_files"] = [dict(binding), dict(binding)]
    candidate["input_metadata"] = {
        k: metadata.get(k)
        for k in ("title", "uploader", "channel_id", "upload_date", "format_id")
    }
    manifest = root / "input-manifest.json"
    save(manifest, {"schema_version": 1, "candidates": [candidate]})
    return manifest


def run_stage(args: list[str], log: Path, deadline: float) -> None:
    """Retain subprocess diagnostics privately, without replaying failed downloads."""
    remaining = int(deadline - time.monotonic())
    if remaining <= 0:
        msg = "The bounded hosted job deadline has elapsed"
        raise TimeoutError(msg)
    with log.open("wb") as stream:
        code = subprocess.run(  # noqa: S603 - fixed sibling Python scripts; no shell
            args,
            stdout=stream,
            stderr=subprocess.STDOUT,
            timeout=remaining,
            check=False,
        ).returncode
    log.chmod(0o600)
    if code:
        msg = "Analysis stage failed; inspect the retained private log"
        raise RuntimeError(msg)


def audit_pages(root: Path, manifest: Path, deadline: float) -> dict:
    """Do not mistake page zero or coarse hits for a complete native audit."""
    scripts = Path(__file__).parent
    audits, natives = [], []
    required = 1
    for page in range(MAX_PAGES):
        if page >= required:
            break
        folder = root / ("page-" + str(page))
        folder.mkdir()
        coarse, native = folder / "audit", folder / "native"
        common = [
            "--manifest",
            str(manifest),
            "--input-directory",
            str(root / "inputs"),
        ]
        run_stage(
            [
                sys.executable,
                str(scripts / "audit_fireplace_media.py"),
                *common,
                "--lag-page",
                str(page),
                "--output",
                str(coarse),
            ],
            folder / "coarse-stage.log",
            deadline,
        )
        receipt = json.loads((coarse / "receipt.json").read_text())
        required = max(
            source[track]["lag_page_count"]
            for source in receipt["results"]
            for track in ("video_analysis", "audio_analysis")
        )
        if required > MAX_PAGES:
            msg = "More bounded pages are needed; admission remains blocked"
            raise ValueError(msg)
        # Delete only this run's owned decoding scratch, never evidence or inputs.
        shutil.rmtree(coarse / "work")
        run_stage(
            [
                sys.executable,
                str(scripts / "confirm_fireplace_pairs.py"),
                *common,
                "--prior-receipt",
                str(coarse / "receipt.json"),
                "--output",
                str(native),
            ],
            folder / "native-stage.log",
            deadline,
        )
        shutil.rmtree(native / "work")
        audits.append(coarse / "receipt.json")
        natives.append(native / "confirmation-receipt.json")
    union = load_sibling("merge_fireplace_pages").merge_receipts(audits, natives)
    save(root / "complete-coverage.json", union)
    return union


def blocked_reason(root: Path) -> str:
    """Classify public access failures without publishing signed stream URLs."""
    for path in sorted((root / "acquisition/logs").glob("*.log"))[:8]:
        with path.open("rb") as stream:
            text = stream.read(65536).decode("utf-8", errors="replace").lower()
        if "sign in to confirm" in text or "not a bot" in text:
            return "provider_sign_in_required"
        if "http error 403" in text:
            return "provider_http_403"
        if "http error 429" in text:
            return "provider_rate_limited"
    return "source_or_analysis_stage_failed"


def prepare_output(output: Path) -> None:
    """Refuse local execution and an existing output before acquiring any media."""
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
    ):
        msg = "Full media work requires genuine GitHub-hosted CI"
        raise ValueError(msg)
    if output.exists():
        msg = "Output must be new owned scratch"
        raise ValueError(msg)
    output.mkdir(parents=True)


def main() -> int:
    """Require an actual GitHub-hosted context and preserve failures as failures."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    descriptor, log_path = tempfile.mkstemp(
        prefix="fireplace-catalog-audit-", suffix=".log"
    )
    started = time.monotonic()
    with os.fdopen(descriptor, "w") as stream:

        def emit(value: dict) -> None:
            value["autolog"] = log_path
            line = json.dumps(value, ensure_ascii=False)
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
            stream.write(line + "\n")
            stream.flush()

        emit({"stage": "start", "candidate": args.candidate})
        result = {
            "schema": "fireplace-catalog-audit/v1",
            "candidate_id": args.candidate,
            "source_sha": os.environ.get("GITHUB_SHA"),
            "run_id": os.environ.get("GITHUB_RUN_ID"),
            "workflow": ".github/workflows/fireplace-catalog-audit.yml",
            "approved_for_catalog": False,
        }
        code = 1
        try:
            prepare_output(args.output)
            candidate = selected_candidate(
                json.loads(args.manifest.read_text()), args.candidate
            )
            manifest = prepare_input(candidate, args.output)
            union = audit_pages(args.output, manifest, started + 1650)
            result.update(
                {
                    "status": "rejected_short_repeat"
                    if any(
                        x["status"] == "confirmed_short_repeat"
                        for x in union["results"]
                    )
                    else "requires_visual_admission",
                    "coverage_complete": union["coverage_complete"],
                    "union_sha256": digest(args.output / "complete-coverage.json"),
                    "input_manifest_sha256": digest(manifest),
                    "retryable": False,
                }
            )
            code = 0
        except (
            OSError,
            ValueError,
            RuntimeError,
            KeyError,
            TypeError,
            TimeoutError,
            subprocess.TimeoutExpired,
        ) as error:
            # The original hosted stage logs contain the exact provider failure.
            # Neither a bot/sign-in wall nor a temporary request failure rejects
            # the recording's quality or grants it approval.
            result.update(
                {
                    "status": "blocked",
                    "retryable": True,
                    "error_class": type(error).__name__,
                    "blocked_reason": blocked_reason(args.output),
                }
            )
        finally:
            result.update(
                {
                    "at": datetime.now(UTC).isoformat(),
                    "returncode": code,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                }
            )
            if args.output.is_dir():
                save(args.output / "pipeline-receipt.json", result)
            emit({"stage": "complete" if code == 0 else "failed", **result})
    return code


if __name__ == "__main__":
    raise SystemExit(main())
