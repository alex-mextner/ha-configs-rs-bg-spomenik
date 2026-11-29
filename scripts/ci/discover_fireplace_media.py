#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Find public fireplace candidates; metadata never grants playback approval."""

from __future__ import annotations

import argparse
import hashlib
import html
import http.client
import json
import os
import re
import sys
import tempfile
import urllib.parse
import urllib.request
from collections import Counter, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Any

PAGE_BYTES = 4 * 1024**2
TOTAL_BYTES = 64 * 1024**2
QUEUE_BYTES = 2 * 1024**2
MAX_NEW = 6
MAX_RETRIES = 3
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
METADATA_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    http.client.HTTPException,
)
PROOF_FIELDS = (
    "real_recording",
    "room_visible",
    "video_loop_seconds",
    "audio_loop_seconds",
)
RETRY_REASONS = {"watch_metadata_unavailable", "ai_disclosure_unchecked"}
METADATA_REASONS = RETRY_REASONS | {
    "capture_unverified",
    "room_unverified",
    "video_repeat_unverified",
    "audio_repeat_unverified",
    "creator_ai_disclosure",
}
REFRESH_FIELDS = (
    "title",
    "uploader",
    "channel_id",
    "duration_seconds",
    "published_at",
    "metadata_checked_at",
    "source_description_sha256",
)
CANDIDATE_FIELDS = set(REFRESH_FIELDS) | {
    "youtube_id",
    "id",
    "kind",
    "url",
    "first_seen_at",
    "discovery_origin",
    "selectable",
    "reasons",
    "verification",
}
QUERIES = (
    "real fireplace room no loop camera recording",
    "English pub fireplace real fire no music",
    "cabin fireplace full room real recording",
)
# Captured from the approved recordings; see docs/fireplace-discovery.md.
CHANNELS = ("UCZpe0xr8vHFKI7JgPH29xGg", "UCflxoE14C6zalJV8s4UXJJA")


def mapping(value: Any) -> dict[str, Any]:
    """Treat unrecognized public page containers as absent metadata."""
    return value if isinstance(value, dict) else {}


def objects(value: Any) -> Iterator[dict[str, Any]]:
    """Visit objects in the provider's order without evaluating page code."""
    pending = deque([value])
    while pending:
        item = pending.popleft()
        if isinstance(item, dict):
            yield item
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def embedded(page: str, marker: str) -> dict[str, Any]:
    """Read an observed YouTube JSON assignment with the standard JSON parser."""
    position = page.find(marker)
    if position < 0:
        return {}
    value, _ = json.JSONDecoder().raw_decode(page[position + len(marker) :])
    return mapping(value)


def creator_discloses_ai(initial: dict[str, Any]) -> bool:
    """Detect explicit disclosure panels, independently of promotional titles."""
    for obj in objects(initial):
        section = mapping(obj.get("howThisWasMadeSectionViewModel"))
        header = mapping(section.get("bodyHeader")).get("content", "")
        if isinstance(header, str) and header.casefold() in {
            "made with ai",
            "altered or synthetic content",
        }:
            return True
    return False


def disclosure_metadata_present(initial: dict[str, Any]) -> bool:
    """Distinguish a parsed watch root from missing or partial panel metadata."""
    contents = mapping(initial.get("contents"))
    return any(
        isinstance(contents.get(name), dict)
        for name in ("twoColumnWatchNextResults", "singleColumnWatchNextResults")
    )


def duration_seconds(details: dict[str, Any]) -> int:
    """Reject changed metadata types rather than silently treating them as zero."""
    raw = details.get("lengthSeconds")
    if raw is None or raw == "":
        return 0
    if type(raw) not in {str, int}:
        message = "Unexpected duration metadata type"
        raise ValueError(message)
    duration = int(raw)
    if duration < 0:
        message = "Negative duration metadata"
        raise ValueError(message)
    return duration


def candidate_from_metadata(
    ident: str, player: dict[str, Any], initial: dict[str, Any], origin: str
) -> dict[str, Any]:
    """Keep realness, room framing, and both repetition periods unverified."""
    details = mapping(player.get("videoDetails"))
    micro = mapping(mapping(player.get("microformat")).get("playerMicroformatRenderer"))
    disclosed = creator_discloses_ai(initial)
    checked = datetime.now(UTC).isoformat()
    reasons = [
        "capture_unverified",
        "room_unverified",
        "video_repeat_unverified",
        "audio_repeat_unverified",
    ]
    if disclosed:
        reasons.append("creator_ai_disclosure")
    elif not disclosure_metadata_present(initial):
        reasons.append("ai_disclosure_unchecked")
    return {
        "youtube_id": ident,
        "id": "youtube-" + ident,
        "kind": "youtube",
        "url": "https://www.youtube.com/watch?v=" + ident,
        "title": details.get("title") or ident,
        "uploader": details.get("author"),
        "channel_id": details.get("channelId"),
        "duration_seconds": duration_seconds(details),
        "published_at": micro.get("publishDate"),
        "first_seen_at": checked,
        "metadata_checked_at": checked,
        "discovery_origin": origin,
        "source_description_sha256": hashlib.sha256(
            details.get("shortDescription", "").encode()
        ).hexdigest(),
        "selectable": False,
        "reasons": reasons,
        "verification": {
            "status": "rejected" if disclosed else "candidate",
            "real_recording": None,
            "room_visible": None,
            "video_loop_seconds": None,
            "audio_loop_seconds": None,
            "reviewed_at": None,
            "evidence": ["https://www.youtube.com/watch?v=" + ident],
        },
    }


def youtube_identity(item: dict[str, Any]) -> str | None:
    """Recognize historical ID-only rows without deleting other source schemas."""
    if item.get("kind") not in {None, "youtube"}:
        return None
    value = item.get("youtube_id") or item.get("id")
    if not isinstance(value, str):
        return None
    value = value.removeprefix("youtube-")
    return value if VIDEO_ID.fullmatch(value) else None


def history_rows(previous: dict[str, Any]) -> list[dict[str, Any]]:
    """Fail clearly on unsupported history instead of silently dropping rows."""
    rows = previous.get("candidates", [])
    if previous.get("version", 1) != 1 or not isinstance(rows, list):
        message = "Unsupported candidate queue schema"
        raise ValueError(message)
    if any(not isinstance(row, dict) for row in rows):
        message = "Candidate history contains a non-object row"
        raise ValueError(message)
    return rows


def complete_machine_metadata(item: dict[str, Any]) -> bool:
    """Exclude incomplete or manually changed rows before retry/publication."""
    if not CANDIDATE_FIELDS.issubset(item):
        return False
    reasons = item["reasons"]
    digest = item["source_description_sha256"]
    return bool(
        isinstance(reasons, list)
        and all(isinstance(reason, str) for reason in reasons)
        and type(item["duration_seconds"]) is int
        and item["duration_seconds"] >= 0
        and isinstance(digest, str)
        and re.fullmatch(r"[a-f0-9]{64}", digest)
        and isinstance(item["first_seen_at"], str)
        and isinstance(item["metadata_checked_at"], str)
    )


def retryable(item: dict[str, Any]) -> bool:
    """Refresh only unreviewed machine metadata, never an operator decision."""
    if not complete_machine_metadata(item):
        return False
    ident = youtube_identity(item)
    proof = mapping(item.get("verification"))
    expected = {"status", "reviewed_at", "evidence", *PROOF_FIELDS}
    if not ident or set(proof) != expected:
        return False
    unreviewed = (
        proof.get("status") == "candidate"
        and proof.get("reviewed_at") is None
        and "creator_ai_disclosure" not in item["reasons"]
    )
    unchanged_proof = all(proof.get(key) is None for key in PROOF_FIELDS)
    incomplete = bool(RETRY_REASONS.intersection(item.get("reasons", [])))
    return bool(
        unreviewed
        and unchanged_proof
        and incomplete
        and item.get("selectable") is False
        and item.get("kind") == "youtube"
        and item.get("youtube_id") == ident
        and item.get("id") == "youtube-" + ident
        and item.get("url") == "https://www.youtube.com/watch?v=" + ident
        and proof.get("evidence") == [item["url"]]
    )


def refresh_metadata(old: dict[str, Any], fresh: dict[str, Any]) -> dict[str, Any]:
    """Retain first-seen identity, notes and all nonmetadata review fields."""
    updated = dict(old)
    fields = (
        ("metadata_checked_at",)
        if "watch_metadata_unavailable" in fresh["reasons"]
        else REFRESH_FIELDS
    )
    updated.update({key: fresh[key] for key in fields})
    updated["reasons"] = [
        reason for reason in old.get("reasons", []) if reason not in METADATA_REASONS
    ] + fresh["reasons"]
    updated["verification"] = {
        **old["verification"],
        "status": fresh["verification"]["status"],
    }
    return updated


def merge_candidates(
    previous: dict[str, Any], found: list[dict[str, Any]], known: set[str]
) -> dict[str, Any]:
    """Preserve every history row; catalog membership only prevents new additions."""
    rows = list(history_rows(previous))
    positions: dict[str | None, list[int]] = {}
    for index, row in enumerate(rows):
        positions.setdefault(youtube_identity(row), []).append(index)
    for item in found:
        ident = youtube_identity(item)
        if ident is None or ident in known:
            continue
        existing = positions.get(ident, [])
        if not existing:
            positions[ident] = [len(rows)]
            rows.append(item)
        elif len(existing) == 1 and retryable(rows[existing[0]]):
            rows[existing[0]] = refresh_metadata(rows[existing[0]], item)
    queue = dict(previous)
    queue.setdefault("version", 1)
    queue.setdefault(
        "policy", "Candidate queue only. No metadata-based playback admission."
    )
    queue.update(candidates=rows, updated_at=datetime.now(UTC).isoformat())
    return queue


class PublicMetadata:
    """Bound all unauthenticated requests and stop at ordinary access failures."""

    def __init__(self) -> None:
        """Start a fresh per-run byte budget."""
        self.bytes = 0

    def get(self, url: str) -> str:
        """Fetch only public HTTPS YouTube metadata with no cookies or proxies."""
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != "www.youtube.com":
            message = "Only public YouTube HTTPS metadata URLs are permitted"
            raise ValueError(message)
        # The HTTPS scheme and public YouTube hostname were validated above.
        request = urllib.request.Request(  # noqa: S310
            url, headers={"User-Agent": "FireplaceCandidateAudit/1.0"}
        )
        # The scheme and host above are fixed; no auth or alternate identity is used.
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            raw = response.read(PAGE_BYTES + 1)
        self.bytes += len(raw)
        if len(raw) > PAGE_BYTES or self.bytes > TOTAL_BYTES:
            message = "Public metadata byte budget exceeded"
            raise ValueError(message)
        return raw.decode("utf-8", errors="replace")


def result_items(initial: dict[str, Any], origin: str) -> list[dict[str, str]]:
    """Extract bounded public search records in both current page layouts."""
    found = {}
    for obj in objects(initial):
        video = mapping(obj.get("videoRenderer"))
        lockup = mapping(obj.get("lockupViewModel"))
        ident = video.get("videoId") or lockup.get("contentId") or ""
        if not isinstance(ident, str) or not VIDEO_ID.fullmatch(ident):
            continue
        title = "".join(
            run.get("text", "") for run in mapping(video.get("title")).get("runs", [])
        )
        metadata = mapping(
            mapping(lockup.get("metadata")).get("lockupMetadataViewModel")
        )
        title = title or mapping(metadata.get("title")).get("content", ident)
        found.setdefault(ident, {"id": ident, "title": title, "origin": origin})
    return list(found.values())[:12]


def index_sources() -> list[str]:
    """Read verified operators and the same three comparable-room searches."""
    feeds = [
        "https://www.youtube.com/feeds/videos.xml?channel_id=" + channel
        for channel in CHANNELS
    ]
    searches = [
        "https://www.youtube.com/results?hl=en&search_query=" + urllib.parse.quote(q)
        for q in QUERIES
    ]
    return feeds + searches


def scan_index(body: str, url: str) -> list[dict[str, str]]:
    """Parse public RSS or search metadata as data, never as executable HTML."""
    if "/feeds/" not in url:
        return result_items(embedded(body, "ytInitialData = "), url)
    entries = []
    for entry in re.findall(r"<entry>(.*?)</entry>", body, flags=re.DOTALL):
        ident = re.search(r"<yt:videoId>([A-Za-z0-9_-]{11})</yt:videoId>", entry)
        title = re.search(r"<title>(.*?)</title>", entry, flags=re.DOTALL)
        if ident:
            entries.append(
                {
                    "id": ident[1],
                    "title": html.unescape(title[1]) if title else ident[1],
                    "origin": url,
                }
            )
    return entries[:12]


def inspect_candidate(
    client: PublicMetadata, item: dict[str, str], errors: list[dict[str, str]]
) -> dict[str, Any]:
    """Keep network, JSON and changed-field failures local to one recording."""
    ident = item["id"]
    try:
        page = client.get("https://www.youtube.com/watch?v=" + ident + "&hl=en")
        player = embedded(page, "ytInitialPlayerResponse = ")
        initial = embedded(page, "ytInitialData = ")
        candidate = candidate_from_metadata(ident, player, initial, item["origin"])
        if not mapping(player.get("videoDetails")):
            candidate["reasons"].append("watch_metadata_unavailable")
    except METADATA_ERRORS as exc:
        errors.append({"id": ident, "error_class": type(exc).__name__})
        candidate = candidate_from_metadata(ident, {}, {}, item["origin"])
        candidate["reasons"].append("watch_metadata_unavailable")
    if "watch_metadata_unavailable" in candidate["reasons"]:
        candidate["title"] = item["title"]
    return candidate


def retry_items(rows: list[dict[str, Any]], known: set[str]) -> list[dict[str, str]]:
    """Revisit the oldest incomplete metadata within a separate small budget."""
    counts = Counter(youtube_identity(row) for row in rows)
    eligible = [
        row
        for row in rows
        if retryable(row)
        and counts[youtube_identity(row)] == 1
        and youtube_identity(row) not in known
    ]
    eligible.sort(key=lambda row: row["metadata_checked_at"])
    return [
        {
            "id": row["youtube_id"],
            "title": row["title"],
            "origin": row["discovery_origin"],
        }
        for row in eligible[:MAX_RETRIES]
    ]


def select_unseen(
    groups: list[list[dict[str, str]]], known: set[str]
) -> list[dict[str, str]]:
    """Take one new ID per origin each round, skipping known/shared IDs for free."""
    pending = deque(iter(group) for group in groups)
    seen, selected = set(known), []
    while pending and len(selected) < MAX_NEW:
        origin = pending.popleft()
        item = next((item for item in origin if item["id"] not in seen), None)
        if item is None:
            continue
        selected.append(item)
        seen.add(item["id"])
        pending.append(origin)
    return selected


def discover(previous: dict[str, Any], known: set[str]) -> dict[str, Any]:
    """Inspect six new recordings plus three oldest incomplete metadata records."""
    client = PublicMetadata()
    rows = history_rows(previous)
    existing = {youtube_identity(item) for item in rows}
    indexed, errors, groups = {}, [], []
    for url in index_sources():
        try:
            items = scan_index(client.get(url), url)
            groups.append(items)
            for item in items:
                indexed.setdefault(item["id"], item)
        except METADATA_ERRORS as exc:
            errors.append({"url": url, "error_class": type(exc).__name__})
    unseen = select_unseen(groups, existing | known)
    retry = retry_items(rows, known)
    found = [inspect_candidate(client, item, errors) for item in unseen]
    refreshed = [inspect_candidate(client, item, errors) for item in retry]
    queue = merge_candidates(previous, found + refreshed, known)
    queue["last_run"] = {
        "source_sha": os.environ.get("GITHUB_SHA"),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "indexed": len(indexed),
        "new_candidates": len(found),
        "metadata_retries": len(refreshed),
        "bytes_downloaded": client.bytes,
        "full_media_downloaded": False,
        "status": "completed" if indexed or retry else "blocked",
        "errors": errors,
    }
    return queue


def main() -> int:
    """Refresh the queue and retain a bounded private autolog, without actors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    previous = json.loads(args.previous.read_text()) if args.previous.exists() else {}
    catalog = json.loads(args.catalog.read_text())
    known = {obj["youtube_id"] for obj in objects(catalog) if obj.get("youtube_id")}
    queue = discover(previous, known)
    raw = json.dumps(queue, ensure_ascii=False, indent=2) + "\n"
    if len(raw.encode()) > QUEUE_BYTES:
        message = "Candidate history exceeds 2 MiB; retain it unchanged"
        raise ValueError(message)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(raw)
    args.output.chmod(0o600)
    descriptor, log_path = tempfile.mkstemp(
        prefix="discovery-", suffix=".log", dir=args.output.parent
    )
    with os.fdopen(descriptor, "w") as stream:
        stream.write(json.dumps(queue["last_run"]) + "\n")
    sys.stdout.write(json.dumps({**queue["last_run"], "autolog": log_path}) + "\n")
    return int(queue["last_run"]["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
