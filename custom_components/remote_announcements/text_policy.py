# Copyright (c) 2026 Alex Ultra
"""Small, deterministic admission rules for event-driven room speech."""

from datetime import time


def in_window(now: time, start: time, end: time) -> bool:
    """Use an inclusive start and exclusive end; equal limits mean silence."""
    if start < end:
        return start <= now < end
    if start > end:
        return now >= start or now < end
    return False


def may_announce(
    *,
    current: str | None,
    expected: str,
    enabled: str,
    now: time,
    window: tuple[time, time],
) -> bool:
    """Recheck a real binary condition after queueing and before dispatch."""
    return (
        expected in ("on", "off")
        and current == expected
        and enabled == "on"
        and in_window(now, *window)
    )
