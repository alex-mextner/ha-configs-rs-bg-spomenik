# Copyright (c) 2026 alex-mextner
"""Discover public recordings without admitting them to automatic playback."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any


def candidate_from_metadata(
    ident: str, player: dict[str, Any], initial: dict[str, Any], origin: str
) -> dict[str, Any]:
    """Build a candidate whose provenance and repetition remain unverified."""
    return {
        "youtube_id": ident,
        "duration_seconds": 0,
        "verification": {"status": "candidate"},
    }


def merge_candidates(
    previous: dict[str, Any], found: list[dict[str, Any]], known: set[str]
) -> dict[str, Any]:
    """Keep a durable candidate queue separate from the admitted catalog."""
    return {"candidates": found}
