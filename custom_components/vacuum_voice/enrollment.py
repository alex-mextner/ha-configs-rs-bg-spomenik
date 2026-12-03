# Copyright (C) 2026 alex-mextner
"""Temporary observation of authorized Dialogs identities, with no command path."""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

ENROLLMENT_TTL = 600
MAX_OBSERVATIONS = 5
MAX_USER_ID = 256


def validate_enrollment_webhook_id(value: Any) -> str:
    """Accept only the exact URL-safe format generated for an observer secret."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        message = "Expected a 43-character URL-safe enrollment webhook ID"
        raise ValueError(message)
    return value


class EnrollmentDeniedError(ValueError):
    """Reject an expired, anonymous or different-skill enrollment request."""


class Enrollment:
    """Hold only bounded opaque user identities for one administrator-started window."""

    def __init__(
        self, skill_id: str, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Start an observation window without accepting any robot dependency."""
        self.skill_id, self.clock = skill_id, clock
        self.deadline = clock() + ENROLLMENT_TTL
        self.user_ids: list[str] = []

    @property
    def active(self) -> bool:
        """Check the deadline even if the event loop has not run its cleanup timer."""
        return bool(self.skill_id and self.clock() < self.deadline)

    def close(self) -> None:
        """Erase all observed identities and make this session unusable."""
        self.user_ids.clear()
        self.skill_id = ""
        self.deadline = 0

    def status(self) -> dict[str, Any]:
        """Return identities only to the authenticated administrator service."""
        if not self.active:
            self.close()
        return {
            "active": self.active,
            "skill_id": self.skill_id,
            "expires_in": max(0, int(self.deadline - self.clock())),
            "user_ids": list(self.user_ids),
        }

    def _user_id(self, data: Any) -> str:
        if (
            not self.active
            or not isinstance(data, dict)
            or data.get("version") != "1.0"
        ):
            self.status()
            raise EnrollmentDeniedError
        session = data.get("session")
        if not isinstance(session, dict) or session.get("skill_id") != self.skill_id:
            raise EnrollmentDeniedError
        user = session.get("user")
        if not isinstance(user, dict):
            raise EnrollmentDeniedError
        user_id = user.get("user_id")
        if not isinstance(user_id, str) or not 0 < len(user_id) <= MAX_USER_ID:
            raise EnrollmentDeniedError
        return user_id

    def observe(self, data: Any) -> dict[str, Any]:
        """Observe the modern per-skill user ID; never accept legacy application IDs."""
        user_id = self._user_id(data)
        if user_id not in self.user_ids and len(self.user_ids) < MAX_OBSERVATIONS:
            self.user_ids.append(user_id)
        return {
            "version": "1.0",
            "response": {
                "text": (
                    "Запрос подключения получен. Завершите настройку в Home Assistant."
                ),
                "end_session": True,
            },
        }
