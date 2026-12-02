# Copyright (C) 2026 alex-mextner
"""Request-scoped Yandex Dialogs protocol on a separate private webhook."""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import TYPE_CHECKING, Any

from .core import MAX_TEXT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

MAX_REQUESTS = 512
REPLAY_TTL = 24 * 60 * 60
IDENTITY_LIMIT = 256
RESPONSE_TIMEOUT = 3.5


class DialogsDeniedError(ValueError):
    """Malformed or unauthorized public input, never forwarded to services."""


class Dialogs:
    """Coalesce retries while retaining an in-flight physical dispatch on timeout."""

    def __init__(
        self,
        skill_id: str,
        user_ids: set[str],
        command: Callable[[str], Awaitable[dict[str, Any]]],
        *,
        timeout: float = RESPONSE_TIMEOUT,
    ) -> None:
        """Keep bounded request replay state separate from robot ownership."""
        self.skill_id, self.user_ids, self.command = skill_id, user_ids, command
        self.timeout = timeout
        self.requests: dict[tuple[str, str, int], tuple[str, float, asyncio.Task]] = {}

    def close(self) -> None:
        """Release request tasks only when Home Assistant itself is shutting down."""
        for _, _, task in self.requests.values():
            if not task.done():
                task.cancel()
        self.requests.clear()

    def _request(self, data: Any) -> tuple[tuple[str, str, int], str]:
        if not isinstance(data, dict) or data.get("version") != "1.0":
            raise DialogsDeniedError
        session, request = data.get("session"), data.get("request")
        if not isinstance(session, dict) or not isinstance(request, dict):
            raise DialogsDeniedError
        user = session.get("user")
        if (
            not self.skill_id
            or not self.user_ids
            or session.get("skill_id") != self.skill_id
            or not isinstance(user, dict)
            or user.get("user_id") not in self.user_ids
        ):
            raise DialogsDeniedError
        session_id, message_id = session.get("session_id"), session.get("message_id")
        text = request.get("command", "")
        if (
            not isinstance(session_id, str)
            or not 0 < len(session_id) <= IDENTITY_LIMIT
            or type(message_id) is not int
            or message_id < 0
            or request.get("type") != "SimpleUtterance"
            or not isinstance(text, str)
            or len(text) > MAX_TEXT
        ):
            raise DialogsDeniedError
        return (self.skill_id, session_id, message_id), text.strip()

    @staticmethod
    def response(text: str) -> dict[str, Any]:
        """Return the documented Dialogs envelope; no shared mutable response."""
        return {
            "version": "1.0",
            "response": {"text": text[:1024], "end_session": False},
        }

    async def handle(self, data: Any) -> dict[str, Any]:
        """Authenticate, deduplicate, and answer within the Dialogs request budget."""
        key, text = self._request(data)
        if not text:
            return self.response(
                "Скажите, какой пылесос, режим и комнату выбрать для уборки."
            )
        fingerprint = hashlib.sha256(text.encode()).hexdigest()
        now = time.monotonic()
        self.requests = {
            k: value
            for k, value in self.requests.items()
            if not value[2].done() or now - value[1] < REPLAY_TTL
        }
        record = self.requests.get(key)
        if record:
            if fingerprint != record[0]:
                raise DialogsDeniedError
            task = record[2]
        else:
            if len(self.requests) >= MAX_REQUESTS:
                return self.response("Слишком много запросов. Попробуйте позже.")
            task = asyncio.create_task(self.command(text))
            self.requests[key] = (fingerprint, now, task)
        try:
            result = await asyncio.wait_for(asyncio.shield(task), self.timeout)
        except TimeoutError:
            return self.response(
                "Команда принята к обработке. Результат будет виден в Home Assistant; "
                "повторять команду не нужно."
            )
        return self.response(result["message"])
