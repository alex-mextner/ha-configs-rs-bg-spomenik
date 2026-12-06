#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Publish reviewed catalog additions as a normal PR; never merge or deploy code."""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPOSITORY = "alex-mextner/ha-configs-rs-bg-spomenik"
WORKFLOW = ".github/workflows/fireplace-catalog.yml"
CATALOG = "scripts/host/kodi_fireplaces.json"
MAX_BYTES = 2 * 1024**2


def require(condition: object, reason: str) -> None:
    """Fail closed on a changed release rather than overwriting newer work."""
    if not condition:
        raise ValueError(reason)


def api(endpoint: str, body: dict | None = None) -> dict | list | None:
    """Use the existing workflow identity only for the fixed repository."""
    gh = shutil.which("gh")
    require(gh, "GitHub CLI is unavailable")
    command = [gh, "api", "repos/" + REPOSITORY + "/" + endpoint]
    options = {"text": True, "capture_output": True, "timeout": 30}
    if body is not None:
        command += ["--method", "POST", "--input", "-"]
        options["input"] = json.dumps(body)
    result = subprocess.run(command, check=False, **options)  # noqa: S603 - fixed CLI, no shell
    require(
        result.returncode == 0,
        "GitHub operation failed; preserve the proposal artifact",
    )
    require(
        len(result.stdout.encode()) <= MAX_BYTES, "GitHub response exceeds the budget"
    )
    return json.loads(result.stdout) if result.stdout.strip() else None


def validate_run(run: dict, source_sha: str) -> None:
    """Require successful actual release CI on this repository's immutable main."""
    require(
        re.fullmatch(r"[a-f0-9]{40}", source_sha)
        and run.get("path") == WORKFLOW
        and run.get("head_sha") == source_sha
        and run.get("head_branch") == "main"
        and run.get("event") == "push"
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and run.get("repository", {}).get("full_name") == REPOSITORY
        and run.get("head_repository", {}).get("full_name") == REPOSITORY,
        "Proposal did not come from the trusted successful main catalog workflow",
    )


def fresh_main(source_sha: str) -> None:
    """Do not base a generated change on a main revision that already moved."""
    actual = api("git/ref/heads/main")["object"]["sha"]
    require(
        actual == source_sha,
        "Main advanced; a later catalog run must regenerate this proposal",
    )


def proposal(root: Path, artifact: Path) -> tuple[bytes, list[str], dict]:
    """Recompute data with trusted checkout code and compare the actual CI artifact."""
    path = root / "scripts/ci/admit_fireplace_catalog.py"
    spec = importlib.util.spec_from_file_location("publish_admission", path)
    admission = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(admission)
    raw = (root / CATALOG).read_bytes()
    require(len(raw) <= MAX_BYTES, "Catalog exceeds the budget")
    original = json.loads(raw)
    previous = {row["id"]: row for row in original["sources"] if row.get("selectable")}
    candidate, additions = admission.propose(root, original, raw, verify_hosted=True)
    summary = admission.verify_catalog(
        root, candidate, verify_hosted=True, previous=previous
    )
    encoded = (
        (json.dumps(candidate, ensure_ascii=False, indent=2) + "\n").encode()
        if additions
        else raw
    )
    matches = list(artifact.rglob("catalog-proposal/kodi_fireplaces.json"))
    require(
        len(matches) == 1, "Actual catalog proposal artifact is missing or ambiguous"
    )
    require(
        matches[0].stat().st_size <= MAX_BYTES and matches[0].read_bytes() == encoded,
        "Recomputed proposal differs from the successful CI artifact",
    )
    return encoded, additions, summary


def create_branch(source_sha: str, raw: bytes, digest: str) -> str:
    """Create one data-only commit; never force a branch or write main."""
    branch = "automation/fireplace-catalog-" + digest[:16]
    refs = api("git/matching-refs/heads/" + branch)
    existing = [item for item in refs if item["ref"] == "refs/heads/" + branch]
    if existing:
        metadata = api("contents/" + CATALOG + "?ref=" + existing[0]["object"]["sha"])
        require(
            metadata.get("encoding") == "base64",
            "Existing proposal content is unsupported",
        )
        present = base64.b64decode("".join(metadata["content"].split()), validate=True)
        require(
            present == raw, "Existing proposal branch has newer or different content"
        )
        return branch
    commit = api("git/commits/" + source_sha)
    blob = api(
        "git/blobs", {"content": base64.b64encode(raw).decode(), "encoding": "base64"}
    )
    tree = api(
        "git/trees",
        {
            "base_tree": commit["tree"]["sha"],
            "tree": [
                {"path": CATALOG, "mode": "100644", "type": "blob", "sha": blob["sha"]}
            ],
        },
    )
    changed = api(
        "git/commits",
        {
            "message": "Admit visually reviewed fireplace recordings",
            "tree": tree["sha"],
            "parents": [source_sha],
        },
    )
    fresh_main(source_sha)
    api("git/refs", {"ref": "refs/heads/" + branch, "sha": changed["sha"]})
    return branch


def publish(root: Path, artifact: Path, run_id: str, source_sha: str) -> dict:
    """Create a reviewable PR and request its ordinary catalog validation."""
    require(run_id.isdigit(), "Release run identity is invalid")
    validate_run(api("actions/runs/" + run_id), source_sha)
    fresh_main(source_sha)
    raw, additions, summary = proposal(root, artifact)
    if not additions:
        return {"status": "no_reviewed_additions", **summary}
    branch = create_branch(source_sha, raw, hashlib.sha256(raw).hexdigest())
    fresh_main(source_sha)
    existing = api("pulls?state=open&base=main&head=alex-mextner:" + branch)
    require(len(existing) <= 1, "Multiple proposal PRs are ambiguous")
    body = (
        "This adds "
        + str(len(additions))
        + " recordings from committed visual admissions.\n\n"
        "Full input/native/union evidence and actual viewed media were bound to the "
        "successful source artifacts before this proposal. Owner selections, "
        "cache identities and runtime history remain preserved.\n\n"
        "New recordings: " + ", ".join(additions) + ".\n\n"
        "Catalog generation and predecessor hash advance together. This requires "
        "normal review and merge; automation does not merge it. After merge "
        "and successful catalog CI, the installed timer refreshes data for the "
        "next ordinary selection without controlling playback.\n\n"
        "Source CI: https://github.com/" + REPOSITORY + "/actions/runs/" + run_id
    )
    pull = (
        existing[0]
        if existing
        else api(
            "pulls",
            {
                "title": "Admit reviewed fireplace recordings",
                "body": body,
                "head": branch,
                "base": "main",
                "draft": True,
            },
        )
    )
    # GITHUB_TOKEN-generated PR events do not trigger another workflow. An
    # explicit dispatch requests real CI without claiming a push or a merge.
    api("actions/workflows/fireplace-catalog.yml/dispatches", {"ref": branch})
    return {
        "status": "reviewable_draft_pr",
        "url": pull["html_url"],
        "added_recording_ids": additions,
        **summary,
    }


def main() -> int:
    """Print private start/end receipts without exposing API credentials."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).parents[2])
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source-sha", required=True)
    args = parser.parse_args()
    descriptor, log_path = tempfile.mkstemp(
        prefix="fireplace-catalog-publish-", suffix=".log"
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
            outcome = publish(
                args.root.resolve(), args.artifact, args.run_id, args.source_sha
            )
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.SubprocessError,
        ) as error:
            code = 1
            outcome = {
                "status": "deferred",
                "error_class": type(error).__name__,
                "reason": str(error),
            }
        emit({"stage": "end", "returncode": code, **outcome})
    return code


if __name__ == "__main__":
    raise SystemExit(main())
