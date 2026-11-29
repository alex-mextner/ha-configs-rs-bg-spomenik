"""Fail-closed fireplace admission and durable recording preferences/history."""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

REPLAY_INTERVAL = 3600.0
CONTENT_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
PREFERENCES = {"normal", "favorite", "exclude"}


def _recurrence_allowed(value: Any) -> bool:
    return value == "none" or (
        type(value) in {int, float}
        and math.isfinite(value)
        and value >= REPLAY_INTERVAL
    )


def admitted(source: dict[str, Any]) -> bool:
    """Require reviewed provenance and both independent recurrence assessments."""
    proof = source.get("verification")
    if not isinstance(proof, dict) or source.get("selectable", True) is not True:
        return False
    duration = source.get("duration_seconds")
    if (
        not isinstance(source.get("content_id"), str)
        or not CONTENT_ID.fullmatch(source["content_id"])
        or type(duration) not in {int, float}
        or not math.isfinite(duration)
        or duration <= 0
        or proof.get("status") != "approved"
        or proof.get("real_recording") is not True
        or proof.get("room_visible") is not True
    ):
        return False
    for key in ("video_loop_seconds", "audio_loop_seconds"):
        value = proof.get(key)
        if not _recurrence_allowed(value):
            return False
    evidence = proof.get("evidence")
    if (
        not isinstance(evidence, list)
        or not evidence
        or any(not isinstance(item, str) or not item.strip() for item in evidence)
    ):
        return False
    try:
        stamp = datetime.fromisoformat(proof["reviewed_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return stamp.tzinfo is not None


class SourcePolicy:
    """Persist cooldown and preferences by footage, independent of upload IDs."""

    def __init__(
        self,
        path: Path,
        writer: Callable[[Path, dict[str, Any]], None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Load private durable policy state without resetting unreadable history."""
        self.path, self.writer, self.clock = path, writer, clock
        self.history: dict[str, float] = {}
        self._reservations: dict[str, str] = {}
        self.preferences: dict[str, str] = {}
        if not path.exists():
            return
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or value.get("version") != 1:
            error_message = "invalid_policy"
            raise ValueError(error_message)
        history, preferences = value.get("history"), value.get("preferences")
        if not isinstance(history, dict) or not isinstance(preferences, dict):
            error_message = "invalid_policy"
            raise TypeError(error_message)
        for key, stamp in history.items():
            if (
                not CONTENT_ID.fullmatch(key)
                or type(stamp) not in {int, float}
                or not math.isfinite(stamp)
                or stamp < 0
            ):
                error_message = "invalid_history"
                raise ValueError(error_message)
        if any(
            not CONTENT_ID.fullmatch(key) or mode not in PREFERENCES
            for key, mode in preferences.items()
        ):
            error_message = "invalid_preferences"
            raise ValueError(error_message)
        self.history, self.preferences = history, preferences

    def save(self) -> None:
        """Atomically retain both preferences and recording cooldowns."""
        self.writer(
            self.path,
            {"version": 1, "history": self.history, "preferences": self.preferences},
        )

    def eligible(self, source: dict[str, Any], *, cooldown: bool = True) -> bool:
        """Apply exclusion and, for automation, the recording cooldown."""
        content = source["content_id"]
        stamp = self.history.get(content)
        return self.preferences.get(content) != "exclude" and (
            not cooldown or stamp is None or self.clock() - stamp >= REPLAY_INTERVAL
        )

    def remember(self, content: str) -> tuple[float | None, str]:
        """Reserve footage durably; retain a token for proven no-dispatch rollback."""
        previous = self.history.get(content)
        token = uuid4().hex
        self.history[content] = self.clock()
        self._reservations[content] = token
        try:
            self.save()
        except Exception:
            self._restore_history(content, previous)
            self._reservations.pop(content, None)
            raise
        return previous, token

    def _restore_history(self, content: str, previous: float | None) -> None:
        if previous is None:
            self.history.pop(content, None)
        else:
            self.history[content] = previous

    def release(self, content: str, reservation: tuple[float | None, str]) -> None:
        """Undo only this reservation when native Open definitely never ran."""
        previous, token = reservation
        if self._reservations.get(content) != token:
            return
        reserved = self.history.get(content)
        self._restore_history(content, previous)
        try:
            self.save()
        except Exception:
            self._restore_history(content, reserved)
            raise
        self._reservations.pop(content, None)

    def preference(self, content: str, value: str) -> None:
        """Persist the requested explicit preference."""
        if value not in PREFERENCES:
            error_message = "invalid_preference"
            raise ValueError(error_message)
        self.preferences[content] = value
        self.save()
