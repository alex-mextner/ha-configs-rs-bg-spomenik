# Copyright (C) 2026 alex-mextner
"""Request-scoped Yandex Dialogs protocol on a separate private webhook."""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import TYPE_CHECKING, Any

from .core import (
    ACTIONS,
    CANCEL_COMMANDS,
    DRY_ACTIONS,
    MAX_TEXT,
    REQUEST_FILLER,
    SEQUENCE_RE,
    STATUS_COMMANDS,
    PlanError,
    Robot,
    activation_target,
    fail,
    has_spatial_target,
    tokens,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

MAX_REQUESTS = 512
REPLAY_TTL = 24 * 60 * 60
IDENTITY_LIMIT = 256
RESPONSE_TIMEOUT = 3.5
# Cleaning nouns, actions and targets remain meaningful beyond grammatical fillers.
ACTIVATION_FILLER = REQUEST_FILLER | {"а"}  # noqa: RUF001 - Russian.


class DialogsDeniedError(ValueError):
    """Malformed or unauthorized public input, never forwarded to services."""


def _original_utterance(request: dict[str, Any]) -> str | None:
    """Validate a supplied protocol field before recovery branch shortcuts."""
    original = request.get("original_utterance")
    if "original_utterance" in request and (
        not isinstance(original, str) or len(original) > MAX_TEXT
    ):
        raise DialogsDeniedError
    return original


def _activation_prefix(prefix: list[str]) -> list[str]:
    """Strip only documented invocation wrappers, preserving the skill selector."""
    if prefix[:1] == ["алиса"]:
        prefix = prefix[1:]
    if not prefix:
        return []
    for invocation in (("попроси",), ("скажи",), ("спроси", "у"), ("узнай", "у")):  # noqa: RUF001 - Russian preposition.
        if prefix[: len(invocation)] != list(invocation):
            continue
        target = prefix[len(invocation) :]
        if target[:1] in (["навык"], ["навыка"], ["навыку"]):
            target = target[1:]
        return target
    error_code = "invalid_activation"
    raise PlanError(error_code, "Уточните обращение к пылесосу и команду уборки.")


def _activation_command(
    text: str, original: Any, new_session: Any, robots: tuple[Robot, ...]
) -> str:
    """Retain a named skill target only beside the unchanged command suffix."""
    if new_session is not True or original is None or not text:
        return text
    words, command = tokens(original), tokens(text)
    if words == command:
        return text
    if not command or words[-len(command) :] != command:
        error_code = "invalid_activation"
        raise PlanError(
            error_code,
            "Уточните обращение и команду: их тексты не совпали.",
        )
    target = _activation_prefix(words[: -len(command)])
    if not target:
        return text
    selector, action = activation_target(" ".join(target), robots)
    if command[:1] == ["сначала"]:
        command = command[1:]
    first = SEQUENCE_RE.split(" ".join(command), maxsplit=1)[0]
    content = set(tokens(first)) - ACTIVATION_FILLER
    if not content and not has_spatial_target(first, robots):
        fail("invalid_sequence", "Уточните первый шаг уборки.")
    if action and (action in DRY_ACTIONS or not content & ACTIONS):
        selector.append(action)
    return " ".join((*selector, *command))


class Dialogs:
    """Coalesce retries while retaining an in-flight physical dispatch on timeout."""

    def __init__(
        self,
        skill_id: str,
        user_ids: set[str],
        command: Callable[[str, tuple[Robot, ...]], Awaitable[dict[str, Any]]],
        *,
        timeout: float = RESPONSE_TIMEOUT,
        catalog: Callable[[], tuple[Robot, ...]] | None = None,
    ) -> None:
        """Keep bounded request replay state separate from robot ownership."""
        self.skill_id, self.user_ids, self.command = skill_id, user_ids, command
        self.timeout = timeout
        self.catalog = catalog
        self.requests: dict[tuple[str, str, int], tuple[str, float, asyncio.Task]] = {}

    def close(self) -> None:
        """Release request tasks only when Home Assistant itself is shutting down."""
        for _, _, task in self.requests.values():
            if not task.done():
                task.cancel()
        self.requests.clear()

    def _request(
        self, data: Any
    ) -> tuple[tuple[str, str, int], str, tuple[Robot, ...]]:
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
        original = _original_utterance(request)
        robots = self.catalog() if self.catalog else ()
        text = _activation_command(
            text.strip(),
            original,
            session.get("new"),
            robots,
        )
        return (self.skill_id, session_id, message_id), text, robots

    @staticmethod
    def response(text: str) -> dict[str, Any]:
        """Return the documented Dialogs envelope; no shared mutable response."""
        return {
            "version": "1.0",
            "response": {"text": text[:1024], "end_session": False},
        }

    async def handle(self, data: Any) -> dict[str, Any]:
        """Authenticate, deduplicate, and answer within the Dialogs request budget."""
        try:
            key, text, robots = self._request(data)
        except PlanError as error:
            return self.response(error.message)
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
            command = data["request"]["command"].strip()
            if " ".join(tokens(command)) not in STATUS_COMMANDS | CANCEL_COMMANDS:
                command = text
            task = asyncio.create_task(self.command(command, robots))
            self.requests[key] = (fingerprint, now, task)
        try:
            result = await asyncio.wait_for(asyncio.shield(task), self.timeout)
        except TimeoutError:
            return self.response(
                "Команда принята к обработке. Результат будет виден в Home Assistant; "
                "повторять команду не нужно."
            )
        return self.response(result["message"])
