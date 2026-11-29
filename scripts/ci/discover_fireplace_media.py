#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Find public fireplace candidates; metadata never grants playback approval."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Any

PAGE_BYTES = 4 * 1024**2
TOTAL_BYTES = 64 * 1024**2
MAX_NEW = 6
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
QUERIES = (
    "real fireplace room no loop camera recording",
    "English pub fireplace real fire no music",
    "cabin fireplace full room real recording",
)
CHANNELS = ("UC_kH6nzXJ-RKasBZ4pBc7SA", "UCQW6ArcP19LC8FvncUjB61Q")


def objects(value: Any) -> Iterator[dict[str, Any]]:
    """Visit JSON objects without evaluating any page-provided code."""
    pending = [value]
    while pending:
        item = pending.pop()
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
    return value if isinstance(value, dict) else {}


def creator_discloses_ai(initial: dict[str, Any]) -> bool:
    """Detect the creator's explicit YouTube AI disclosure, independent of titles."""
    for obj in objects(initial):
        section = obj.get("howThisWasMadeSectionViewModel", {})
        header = section.get("bodyHeader", {}).get("content", "")
        if header.casefold() == "made with ai":
            return True
    return False


def candidate_from_metadata(
    ident: str, player: dict[str, Any], initial: dict[str, Any], origin: str
) -> dict[str, Any]:
    """Keep realness, room framing, and both repetition periods unverified."""
    details = player.get("videoDetails", {})
    micro = player.get("microformat", {}).get("playerMicroformatRenderer", {})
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
    return {
        "youtube_id": ident,
        "id": "youtube-" + ident,
        "kind": "youtube",
        "url": "https://www.youtube.com/watch?v=" + ident,
        "title": details.get("title") or ident,
        "uploader": details.get("author"),
        "channel_id": details.get("channelId"),
        "duration_seconds": int(details.get("lengthSeconds") or 0),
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


def merge_candidates(
    previous: dict[str, Any], found: list[dict[str, Any]], known: set[str]
) -> dict[str, Any]:
    """Preserve review history and remove IDs already present in the main catalog."""
    items = {
        item["youtube_id"]: item
        for item in previous.get("candidates", [])
        if item.get("youtube_id") and item["youtube_id"] not in known
    }
    for item in found:
        ident = item["youtube_id"]
        if ident not in known:
            items.setdefault(ident, item)
    return {
        "version": 1,
        "candidates": list(items.values()),
        "policy": "Candidate queue only. No metadata-based playback admission.",
        "updated_at": datetime.now(UTC).isoformat(),
    }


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
        video = obj.get("videoRenderer", {})
        lockup = obj.get("lockupViewModel", {})
        ident = video.get("videoId") or lockup.get("contentId") or ""
        if not VIDEO_ID.fullmatch(ident):
            continue
        title = "".join(
            run.get("text", "") for run in video.get("title", {}).get("runs", [])
        )
        title = title or lockup.get("metadata", {}).get(
            "lockupMetadataViewModel", {}
        ).get("title", {}).get("content", ident)
        found.setdefault(ident, {"id": ident, "title": title, "origin": origin})
    return list(found.values())[:12]


def index_sources() -> list[str]:
    """Prefer operator feeds while also searching for comparable new recordings."""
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
    """Collect a fresh creator disclosure when the ordinary watch page is readable."""
    ident = item["id"]
    player, initial = {}, {}
    try:
        page = client.get("https://www.youtube.com/watch?v=" + ident + "&hl=en")
        player = embedded(page, "ytInitialPlayerResponse = ")
        initial = embedded(page, "ytInitialData = ")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        errors.append({"id": ident, "error": str(exc)})
    candidate = candidate_from_metadata(ident, player, initial, item["origin"])
    if not player.get("videoDetails"):
        candidate["title"] = item["title"]
        candidate["reasons"].append("watch_metadata_unavailable")
    return candidate


def discover(previous: dict[str, Any], known: set[str]) -> dict[str, Any]:
    """Inspect at most six new recordings and retain every unresolved review."""
    client = PublicMetadata()
    existing = {
        item["youtube_id"]
        for item in previous.get("candidates", [])
        if item.get("youtube_id")
    }
    indexed, errors = {}, []
    for url in index_sources():
        try:
            for item in scan_index(client.get(url), url):
                indexed.setdefault(item["id"], item)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            errors.append({"url": url, "error": str(exc)})
    unseen = [item for ident, item in indexed.items() if ident not in existing | known]
    found = [inspect_candidate(client, item, errors) for item in unseen[:MAX_NEW]]
    queue = merge_candidates(previous, found, known)
    queue["last_run"] = {
        "source_sha": os.environ.get("GITHUB_SHA"),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "indexed": len(indexed),
        "new_candidates": len(found),
        "bytes_downloaded": client.bytes,
        "full_media_downloaded": False,
        "status": "completed" if indexed else "blocked",
        "errors": errors,
    }
    return queue


def main() -> int:
    """Refresh the persistent queue without writing the playback catalog."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    previous = json.loads(args.previous.read_text()) if args.previous.exists() else {}
    catalog = json.loads(args.catalog.read_text())
    known = {obj["youtube_id"] for obj in objects(catalog) if obj.get("youtube_id")}
    queue = discover(previous, known)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.write(json.dumps(queue["last_run"]) + "\n")
    return int(queue["last_run"]["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
