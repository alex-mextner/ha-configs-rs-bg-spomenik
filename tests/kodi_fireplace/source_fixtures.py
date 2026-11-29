"""Explicit reviewed synthetic sources for offline state-machine fixtures."""

from copy import deepcopy
from typing import Any


def reviewed(source) -> dict[str, Any]:
    value = deepcopy(source)
    value.setdefault("content_id", value["id"])
    value.setdefault("duration_seconds", 3154)
    value.setdefault(
        "verification",
        {
            "status": "approved",
            "real_recording": True,
            "room_visible": True,
            "video_loop_seconds": "none",
            "audio_loop_seconds": "none",
            "reviewed_at": "2026-11-29T00:00:00+00:00",
            "evidence": ["offline synthetic fixture; not a real admission"],
        },
    )
    return value
