#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Install reviewed, monotonic fireplace catalog data without controlling playback."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

REPOSITORY = "alex-mextner/ha-configs-rs-bg-spomenik"
WORKFLOW = ".github/workflows/fireplace-catalog.yml"
CATALOG_PATH = "scripts/host/kodi_fireplaces.json"
API_ROOT = "https://api.github.com/repos/" + REPOSITORY
RAW_ROOT = "https://raw.githubusercontent.com/" + REPOSITORY
MAX_BYTES = 2 * 1024**2
MAX_SOURCES = 512
MAX_REFERENCES = 16
MAX_REFERENCE_LENGTH = 1024
CONTRACT = 2
MIN_REPEAT_SECONDS = 3600
MAX_GENERATION = 1_000_000_000
SHA = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"[a-f0-9]{64}")
IDENTITY = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
THEMES = frozenset({"halloween", "christmas", "new_year"})
IMMUTABLE_FIELDS = (
    "id",
    "kind",
    "content_id",
    "youtube_id",
    "filename",
    "sha256",
    "source_range_seconds",
    "video_provenance",
    "audio_provenance",
)


class ReviewedCatalog(NamedTuple):
    """Bind an immutable catalog to the exact successful CI run."""

    source_sha: str
    run_id: int
    catalog_sha256: str


class CatalogError(ValueError):
    """A data or preimage mismatch that must preserve the installed catalog."""


def require(condition: object, reason: str) -> None:
    """Keep boundary failures explicit and free of remote content."""
    if not condition:
        raise CatalogError(reason)


def checksum(raw: bytes) -> str:
    """Hash exact installed or fetched bytes."""
    return hashlib.sha256(raw).hexdigest()


def parse(raw: bytes) -> dict:
    """Read bounded finite JSON data, never executable artifact code."""
    require(len(raw) <= MAX_BYTES, "catalog_over_budget")
    result = json.loads(raw)
    require(isinstance(result, dict), "catalog_not_object")
    json.dumps(result, allow_nan=False)
    return result


def read(path: Path) -> bytes:
    """Refuse symlinks and nonregular or oversized local catalog data."""
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode), "catalog_not_regular")
    require(info.st_size <= MAX_BYTES, "catalog_over_budget")
    return path.read_bytes()


def references(value: object) -> bool:
    """Require evidence references rather than an empty approval label."""
    return (
        isinstance(value, list)
        and 0 < len(value) <= MAX_REFERENCES
        and all(
            isinstance(x, str) and 0 < len(x) <= MAX_REFERENCE_LENGTH for x in value
        )
    )


def allowed_loop(value: object) -> bool:
    """Keep unknown recurrence distinct from a verified allowed interval."""
    return value == "none" or (
        type(value) in (int, float)
        and math.isfinite(value)
        and value >= MIN_REPEAT_SECONDS
    )


def validate_selected(source: dict) -> None:
    """Check production metadata without inventing authenticity from a title."""
    themes = source.get("themes")
    require(
        isinstance(themes, list)
        and all(isinstance(x, str) and x in THEMES for x in themes)
        and len(set(themes)) == len(themes),
        "unsupported_or_duplicate_themes",
    )
    require(references(source.get("theme_evidence")), "theme_evidence_missing")
    family = source.get("scene_family")
    require(
        isinstance(family, str) and IDENTITY.fullmatch(family), "scene_family_missing"
    )
    require(references(source.get("scene_family_evidence")), "scene_evidence_missing")
    content = source.get("content_id")
    require(
        isinstance(content, str) and IDENTITY.fullmatch(content),
        "content_identity_missing",
    )
    verification = source.get("verification")
    require(isinstance(verification, dict), "verification_missing")
    selection = source.get("selection", {})
    require(isinstance(selection, dict), "selection_invalid")
    if selection.get("basis") == "user_selected":
        require(
            references(selection.get("evidence")), "owner_selection_evidence_missing"
        )
        return
    require(
        verification.get("status") == "approved"
        and verification.get("real_recording") is True
        and verification.get("room_visible") is True,
        "source_not_verified",
    )
    require(
        allowed_loop(verification.get("video_loop_seconds"))
        and allowed_loop(verification.get("audio_loop_seconds")),
        "recurrence_not_verified",
    )
    require(references(verification.get("evidence")), "verification_evidence_missing")


def validate_catalog(data: dict) -> None:
    """Require the compatible generation and explicit scene metadata."""
    require(
        type(data.get("version")) is int and data["version"] == 1,
        "catalog_schema_invalid",
    )
    require(
        data.get("catalog_contract_version") == CONTRACT,
        "incompatible_catalog_contract",
    )
    generation = data.get("catalog_generation")
    require(
        type(generation) is int and 0 < generation < MAX_GENERATION,
        "catalog_generation_missing",
    )
    sources = data.get("sources")
    require(
        isinstance(sources, list) and 0 < len(sources) <= MAX_SOURCES,
        "source_count_invalid",
    )
    seen = set()
    for source in sources:
        require(isinstance(source, dict), "source_not_object")
        ident = source.get("id")
        require(
            isinstance(ident, str) and IDENTITY.fullmatch(ident),
            "source_identity_invalid",
        )
        require(ident not in seen, "duplicate_source_identity")
        seen.add(ident)
        require(type(source.get("selectable", False)) is bool, "selectable_not_boolean")
        if source.get("selectable"):
            validate_selected(source)


def validate_addition(source: dict) -> None:
    """Require a reviewed audit admission for each new automatically playable source."""
    if not source.get("selectable"):
        return
    require(
        source.get("kind") == "youtube", "new_local_media_requires_regular_installer"
    )
    require(
        source.get("selection", {}).get("basis") != "user_selected",
        "new_owner_exception_requires_regular_installer",
    )
    admission = source.get("admission")
    require(isinstance(admission, dict), "new_source_admission_missing")
    require(
        references(admission.get("evidence"))
        and isinstance(admission.get("review_sha256"), str)
        and DIGEST.fullmatch(admission["review_sha256"]),
        "new_source_admission_unbound",
    )


def preserve_installed(previous: dict, candidate: dict) -> None:
    """Keep existing Lena references, identities, cache bytes and ownership."""
    old = {s["id"]: s for s in previous["sources"]}
    new = {s["id"]: s for s in candidate["sources"]}
    require(old.keys() <= new.keys(), "catalog_would_remove_existing_sources")
    for ident, source in old.items():
        require(
            all(source.get(k) == new[ident].get(k) for k in IMMUTABLE_FIELDS),
            "catalog_would_change_existing_media_identity",
        )
        if not source.get("selectable") and new[ident].get("selectable"):
            validate_addition(new[ident])
        if source.get("selectable"):
            require(
                new[ident].get("selectable") is True,
                "catalog_would_disable_existing_source",
            )
        if source.get("selection", {}).get("basis") == "user_selected":
            require(
                new[ident].get("selection", {}).get("basis") == "user_selected",
                "catalog_would_remove_owner_choice",
            )
    for ident in new.keys() - old.keys():
        validate_addition(new[ident])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward a data request to another origin."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        """Reject every redirect callback without issuing another request."""
        message = "unexpected_data_redirect"
        raise CatalogError(message)


def fetch(url: str) -> bytes:
    """Read fixed-repository public JSON with bounded bytes and no credentials."""
    require(
        url.startswith((API_ROOT + "/", RAW_ROOT + "/")),
        "untrusted_data_origin",
    )
    request = urllib.request.Request(  # noqa: S310 - fixed HTTPS origins checked above
        url,
        headers={
            "User-Agent": "ha-fireplace-catalog-sync/1",
            "Accept": "application/vnd.github+json",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=20) as response:
        raw = response.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES, "catalog_over_budget")
    return raw


def api(endpoint: str) -> dict:
    """Read only a fixed repository endpoint."""
    return parse(fetch(API_ROOT + "/" + endpoint))


def check_run(run: dict, source_sha: str, workflow_id: int, *, main_only: bool) -> None:
    """Bind successful CI to the exact workflow, repository and immutable source."""
    require(
        isinstance(run.get("repository"), dict)
        and isinstance(run.get("head_repository"), dict),
        "catalog_ci_repository_missing",
    )
    require(
        run.get("workflow_id") == workflow_id
        and run.get("path") == WORKFLOW
        and run.get("head_sha") == source_sha
        and run.get("event") == "push"
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and run["repository"].get("full_name") == REPOSITORY
        and run["head_repository"].get("full_name") == REPOSITORY,
        "catalog_ci_identity_mismatch",
    )
    require(not main_only or run.get("head_branch") == "main", "catalog_ci_not_main")


def trusted_workflow_id() -> int:
    """Resolve the fixed workflow path, not a supplied human-readable run name."""
    workflow = api("actions/workflows/fireplace-catalog.yml")
    require(workflow.get("path") == WORKFLOW, "catalog_workflow_identity_mismatch")
    require(
        type(workflow.get("id")) is int and workflow["id"] > 0,
        "catalog_workflow_id_invalid",
    )
    return workflow["id"]


def released_candidate() -> tuple[bytes, str, int]:
    """Require successful catalog CI for current main before fetching immutable data."""
    source_sha = api("git/ref/heads/main").get("object", {}).get("sha")
    require(
        isinstance(source_sha, str) and SHA.fullmatch(source_sha), "main_sha_invalid"
    )
    workflow_id = trusted_workflow_id()
    runs = api(
        "actions/workflows/" + str(workflow_id) + "/runs?branch=main&event=push"
        "&status=success&per_page=10&head_sha=" + source_sha
    ).get("workflow_runs", [])
    for run in runs:
        try:
            check_run(run, source_sha, workflow_id, main_only=True)
        except CatalogError:
            continue
        return (
            fetch(RAW_ROOT + "/" + source_sha + "/" + CATALOG_PATH),
            source_sha,
            run["id"],
        )
    msg = "current_main_catalog_ci_not_ready"
    raise CatalogError(msg)


def validate_baseline(baseline: dict) -> None:
    """Reject damaged state before using it in a lineage query."""
    require(
        isinstance(baseline.get("source_sha"), str)
        and SHA.fullmatch(baseline["source_sha"])
        and isinstance(baseline.get("catalog_sha256"), str)
        and DIGEST.fullmatch(baseline["catalog_sha256"]),
        "catalog_baseline_identity_invalid",
    )
    require(
        baseline.get("catalog_contract_version") == CONTRACT
        and type(baseline.get("catalog_generation")) is int
        and baseline["catalog_generation"] > 0,
        "catalog_baseline_contract_invalid",
    )


def lineage(baseline: dict, candidate: dict, source_sha: str, digest: str) -> None:
    """Allow exact bytes or a monotonic successor, never an older main catalog."""
    validate_baseline(baseline)
    if digest == baseline["catalog_sha256"]:
        require(
            candidate["catalog_generation"] == baseline["catalog_generation"],
            "same_bytes_generation_mismatch",
        )
        return
    require(
        candidate["catalog_generation"] > baseline["catalog_generation"],
        "catalog_would_downgrade_generation",
    )
    if candidate.get("previous_catalog_sha256") == baseline["catalog_sha256"]:
        return
    relation = api(
        "compare/" + baseline["source_sha"] + "..." + source_sha + "?per_page=1"
    )
    require(
        relation.get("status") == "ahead"
        and relation.get("merge_base_commit", {}).get("sha") == baseline["source_sha"],
        "catalog_not_descendant_or_reviewed_successor",
    )


def write_atomic(
    path: Path, raw: bytes, *, mode: int = 0o600, owner: tuple[int, int] | None = None
) -> None:
    """Fsync a same-directory temporary file before replacing its destination."""
    descriptor, name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            if owner is not None:
                os.fchown(stream.fileno(), *owner)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, data: dict) -> None:
    """Persist small private transaction or baseline state."""
    write_atomic(path, (json.dumps(data, sort_keys=True, indent=2) + "\n").encode())


class HeldCatalogLock:
    """An active writer context bound to its descriptor and exact state path."""

    def __init__(self, descriptor: int, state: Path) -> None:
        """Bind this context to one live writer descriptor."""
        self.descriptor = descriptor
        self.state = state.resolve()
        self.active = True

    def validate(self, state: Path) -> None:
        """Refuse expired contexts or replacement lock inodes before an apply."""
        require(self.active and self.state == state.resolve(), "catalog_lock_not_held")
        current = os.fstat(self.descriptor)
        expected = (state.parent / "fireplace-catalog.lock").lstat()
        require(
            stat.S_ISREG(expected.st_mode)
            and (current.st_dev, current.st_ino) == (expected.st_dev, expected.st_ino),
            "catalog_lock_identity_changed",
        )
        fcntl.flock(self.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextlib.contextmanager
def catalog_lock(state: Path) -> Iterator[HeldCatalogLock]:
    """Hold one writer lock across the normal operator's entire apply/readback."""
    state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state.parent / "fireplace-catalog.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    held = HeldCatalogLock(descriptor, state)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield held
    finally:
        held.active = False
        os.close(descriptor)


def recover(catalog: Path, state: Path) -> None:
    """Finish our exact interrupted transaction without overwriting a third version."""
    pending = state.with_suffix(".pending.json")
    if not pending.exists():
        return
    transaction = parse(read(pending))
    validate_baseline(transaction["baseline"])
    current = checksum(read(catalog))
    baseline = parse(read(state)) if state.exists() else None
    require(
        baseline is None
        or baseline["catalog_sha256"]
        in {
            transaction["previous_sha256"],
            transaction["baseline"]["catalog_sha256"],
        },
        "catalog_transaction_baseline_changed",
    )
    if current == transaction["baseline"]["catalog_sha256"]:
        write_json(state, transaction["baseline"])
    else:
        require(
            current == transaction["previous_sha256"],
            "catalog_transaction_preimage_changed",
        )
    pending.unlink()


def apply_catalog(
    catalog: Path, state: Path, raw: bytes, release: ReviewedCatalog, expected: str
) -> dict:
    """Replace only catalog data, preserving ownership, playback and history."""
    require(checksum(raw) == release.catalog_sha256, "release_catalog_digest_differs")
    current_raw = read(catalog)
    require(checksum(current_raw) == expected, "catalog_preimage_changed")
    previous, candidate = parse(current_raw), parse(raw)
    validate_catalog(candidate)
    preserve_installed(previous, candidate)
    info = catalog.stat()
    require(info.st_uid == os.geteuid(), "catalog_owner_differs")
    baseline = {
        "schema": "fireplace-catalog-baseline/v1",
        "source_sha": release.source_sha,
        "catalog_sha256": checksum(raw),
        "catalog_generation": candidate["catalog_generation"],
        "catalog_contract_version": CONTRACT,
        "run_id": release.run_id,
        "at": datetime.now(UTC).isoformat(),
    }
    backups = state.parent / "catalog-backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    backup = backups / (expected + ".json")
    if backup.exists():
        require(checksum(read(backup)) == expected, "catalog_backup_differs")
    else:
        write_atomic(backup, current_raw)
    write_json(
        state.with_suffix(".pending.json"),
        {"previous_sha256": expected, "baseline": baseline},
    )
    require(checksum(read(catalog)) == expected, "catalog_preimage_changed")
    write_atomic(
        catalog, raw, mode=stat.S_IMODE(info.st_mode), owner=(info.st_uid, info.st_gid)
    )
    write_json(state, baseline)
    state.with_suffix(".pending.json").unlink()
    return baseline


def sync(catalog: Path, state: Path) -> dict:
    """Refresh reviewed data without a host API, restart, power or playback command."""
    with catalog_lock(state):
        recover(catalog, state)
        require(state.exists(), "installed_catalog_baseline_required")
        baseline = parse(read(state))
        current = read(catalog)
        require(
            checksum(current) == baseline["catalog_sha256"],
            "installed_catalog_changed_outside_lock",
        )
        raw, source_sha, run_id = released_candidate()
        candidate = parse(raw)
        validate_catalog(candidate)
        lineage(baseline, candidate, source_sha, checksum(raw))
        if (
            checksum(raw) == baseline["catalog_sha256"]
            and source_sha == baseline["source_sha"]
        ):
            return {"status": "unchanged", "source_sha": source_sha}
        updated = apply_catalog(
            catalog,
            state,
            raw,
            ReviewedCatalog(source_sha, run_id, checksum(raw)),
            baseline["catalog_sha256"],
        )
        return {"status": "updated", **updated}


def install_under_lock(
    held: HeldCatalogLock,
    catalog: Path,
    source: Path,
    release: ReviewedCatalog,
    previous: str,
) -> dict:
    """Validate and install inside the same operator-owned writer context."""
    require(isinstance(held, HeldCatalogLock), "catalog_lock_context_required")
    state = held.state
    held.validate(state)
    source_sha, run_id, expected = release
    require(
        SHA.fullmatch(source_sha)
        and DIGEST.fullmatch(expected)
        and DIGEST.fullmatch(previous),
        "invalid_installer_pin",
    )
    raw = read(source)
    require(checksum(raw) == expected, "artifact_catalog_digest_differs")
    run = api("actions/runs/" + str(run_id))
    workflow_id = run.get("workflow_id")
    require(type(workflow_id) is int and workflow_id > 0, "catalog_workflow_id_invalid")
    workflow = api("actions/workflows/" + str(workflow_id))
    require(workflow.get("path") == WORKFLOW, "catalog_workflow_identity_mismatch")
    check_run(run, source_sha, workflow_id, main_only=False)
    held.validate(state)
    recover(catalog, state)
    if state.exists():
        lineage(parse(read(state)), parse(raw), source_sha, checksum(raw))
    return apply_catalog(catalog, state, raw, release, previous)


def install(
    catalog: Path,
    state: Path,
    source: Path,
    release: ReviewedCatalog,
    previous: str,
) -> dict:
    """Give the ordinary CLI the same validated context as the release operator."""
    with catalog_lock(state) as held:
        return install_under_lock(held, catalog, source, release, previous)


def main() -> int:
    """Emit a private autolog at start and end, including bounded deferral reasons."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("sync", "install"))
    parser.add_argument(
        "--catalog", type=Path, default=Path.home() / ".local/bin/kodi_fireplaces.json"
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path.home() / ".config/ha-host-actions/fireplace-catalog-baseline.json",
    )
    parser.add_argument("--from-file", type=Path)
    parser.add_argument("--source-sha")
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--expected-sha256")
    parser.add_argument("--expected-previous-sha256")
    args = parser.parse_args()
    descriptor, log_path = tempfile.mkstemp(
        prefix="fireplace-catalog-sync-", suffix=".log"
    )
    with os.fdopen(descriptor, "w") as stream:
        start = {"stage": "start", "action": args.action, "autolog": log_path}
        sys.stdout.write(json.dumps(start) + "\n")
        sys.stdout.flush()
        stream.write(json.dumps(start) + "\n")
        stream.flush()
        code = 0
        try:
            if args.action == "sync":
                outcome = sync(args.catalog, args.state)
            else:
                require(
                    all(
                        (
                            args.from_file,
                            args.source_sha,
                            args.run_id,
                            args.expected_sha256,
                            args.expected_previous_sha256,
                        )
                    ),
                    "installer_pins_required",
                )
                outcome = install(
                    args.catalog,
                    args.state,
                    args.from_file,
                    ReviewedCatalog(args.source_sha, args.run_id, args.expected_sha256),
                    args.expected_previous_sha256,
                )
        except (OSError, ValueError, KeyError, TypeError) as error:
            outcome = {
                "status": "deferred",
                "reason": str(error)
                if isinstance(error, CatalogError)
                else type(error).__name__,
            }
            code = 1
        result = {"stage": "end", "autolog": log_path, "returncode": code, **outcome}
        sys.stdout.write(json.dumps(result) + "\n")
        sys.stdout.flush()
        stream.write(json.dumps(result) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
