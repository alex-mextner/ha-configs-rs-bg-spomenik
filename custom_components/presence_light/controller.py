"""One coalescing asynchronous writer for a deterministic light policy."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .policy import Command, Policy

ACK_RETRY_SECONDS = 30
STORAGE_RETRY_SECONDS = 30
COLOR_TOLERANCE_KELVIN = 50
_LOGGER = logging.getLogger(__name__)


class ControllerStoppedError(RuntimeError):
    """The writer stopped before a waiting request could complete."""


class Controller:
    """Serialize writes and retain intent until the actuator reports it."""

    def __init__(
        self,
        policy: Policy,
        send: Callable[[Command], Awaitable[Command | None]],
        persist: Callable[[dict], Awaitable[None]],
        clock: Callable[[], tuple[float, float, int]],
        changed: Callable[[], None] = lambda: None,
    ) -> None:
        """Bind the policy to one clock, persistence backend, and transport."""
        self.policy = policy
        self._send = send
        self._persist = persist
        self._clock = clock
        self._changed = changed
        self._task: asyncio.Task | None = None
        self._requested = False
        self._closed = False
        self._saved_revision = 0
        self._last_sent: tuple[Any, ...] | None = None
        self.storage_error: str | None = None
        self._storage_failed_revision: int | None = None
        self._storage_retry_after = 0.0
        self.transport_error: str | None = None
        self._pending: Command | None = None
        self._confirmed: Command | None = None
        self._confirmed_intent = 0
        self._sent_at = 0.0
        self._failed_generation: int | None = None
        self._retry_after = 0.0

    def reopen(self) -> None:
        """Resume the same entity after removal without losing semantic intent."""
        if not self._closed:
            return
        if self._task is not None and not self._task.done():
            message = "The previous presence-light writer has not finished closing"
            raise RuntimeError(message)
        self._closed = False
        self._task = None
        self._requested = False
        self._last_sent = None
        self._pending = None
        self._failed_generation = None
        self._retry_after = 0.0
        self._storage_retry_after = 0.0
        self.transport_error = None

    def _wake(self) -> None:
        if self._closed:
            return
        self._requested = True
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        self._changed()

    def presence(self, *, occupied: bool | None) -> None:
        """Record radar evidence before scheduling the serialized writer."""
        self.policy.observe_presence(occupied=occupied, now=self._clock()[0])
        self._wake()

    def light(
        self,
        *,
        on: bool | None,
        brightness: int | None,
        kelvin: int | None = None,
    ) -> None:
        """Reconcile actuator feedback against the current semantic intent."""
        if self._last_sent is not None and on is not None and on != self._last_sent[1]:
            self._last_sent = None
        self.policy.observe_light(on=on, brightness=brightness, kelvin=kelvin)
        if self._confirmed_intent != self.policy.intent_revision:
            self._confirmed = None
        if self._confirmed is not None:
            # A transport generation changes on a pause; the same visit's
            # accepted intent remains valid until manual intent or vacancy wins.
            self._confirmed = replace(
                self._confirmed, generation=self.policy.generation
            )
        if (
            self._confirmed is not None
            and not self._matches(self._confirmed)
            and self.policy.reconcile_accepted(self._confirmed)
        ):
            # Only explicit HA requests establish manual intent. Feedback must
            # reconcile the current accepted target even without own context.
            self._last_sent = None
        if self._pending is not None and self._matches(self._pending):
            self._accept(self._pending)
            self._pending = None
        self._wake()

    def approach(self, *, active: bool | None) -> None:
        """Update the optional approach input and cancel obsolete work."""
        self.policy.observe_approach(active=active, _now=self._clock()[0])
        self._wake()

    def manual_off(self) -> None:
        """Record manual off synchronously before persistence or transport."""
        now, wall, _ = self._clock()
        self.policy.manual_off(now, wall)
        self._wake()

    def manual_on(
        self, brightness: int | None = None, kelvin: int | None = None
    ) -> None:
        """Record an explicit HA on or brightness request."""
        self.policy.manual_on(self._clock()[0], brightness, kelvin)
        self._wake()

    def tick(self) -> None:
        """Schedule one coalesced evaluation of the current policy."""
        self._wake()

    async def flush(self) -> None:
        """Wait for scheduled work without leaking the writer's cancellation."""
        message = "Presence-light writer stopped before completing the request"
        while True:
            task = self._task
            if self._closed or (task is not None and task.cancelled()):
                raise ControllerStoppedError(message)
            if task is None or task.done():
                return
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                caller = asyncio.current_task()
                if caller is not None and caller.cancelling():
                    raise
                raise ControllerStoppedError(message) from None

    async def _save(self, *, force: bool = False) -> None:
        if self._saved_revision == self.policy.revision and self.storage_error is None:
            return
        revision = self.policy.revision
        now, wall, _ = self._clock()
        if (
            not force
            and self.storage_error is not None
            and self._storage_failed_revision == revision
            and now < self._storage_retry_after
        ):
            return
        try:
            await self._persist(self.policy.snapshot(now, wall))
        except Exception as error:
            message = str(error)
            if message != self.storage_error:
                _LOGGER.exception("Unable to persist presence-light manual state")
            self.storage_error = message
            self._storage_failed_revision = revision
            self._storage_retry_after = self._clock()[0] + STORAGE_RETRY_SECONDS
        else:
            self._saved_revision = revision
            self.storage_error = None
            self._storage_failed_revision = None
            self._storage_retry_after = 0.0

    async def _run(self) -> None:
        while self._requested and not self._closed:
            self._requested = False
            if (
                self._pending is not None
                and self._clock()[0] - self._sent_at >= ACK_RETRY_SECONDS
            ):
                self._last_sent = None
                self._pending = None
                self.transport_error = "Actuator did not confirm the last command"
            self.policy.tick(*self._clock())
            await self._save()
            if self._closed:
                break
            command = self.policy.tick(*self._clock())
            # A manual request may have arrived while persistence was awaiting.
            if (
                self._saved_revision != self.policy.revision
                and self.storage_error is None
            ):
                self._requested = True
                continue
            if command is None or (
                command.automatic and self.storage_error is not None
            ):
                self._changed()
                continue
            if command.key == self._last_sent:
                if self._pending is not None and self._matches(self._pending):
                    self._accept(self._pending)
                    self._pending = None
                self._changed()
                continue
            if (
                self._failed_generation == command.generation
                and self._clock()[0] < self._retry_after
            ):
                self._changed()
                continue
            await self._dispatch(command)
            self._changed()

    async def _dispatch(self, command: Command) -> None:
        if command.generation != self.policy.generation or self._closed:
            self._requested = True
            return
        try:
            effective = await self._send(command)
        except Exception as error:
            _LOGGER.exception("Presence-light transport request failed")
            self.transport_error = str(error)
            self._failed_generation = command.generation
            self._retry_after = self._clock()[0] + max(
                ACK_RETRY_SECONDS, self.policy.config.step_seconds
            )
            self._requested = command.generation != self.policy.generation
        else:
            self._failed_generation = None
            # Keep the requested key for deduplication; confirmation uses the
            # transport's effective (capability-clamped) target.
            self._last_sent = command.key
            self._sent_at = self._clock()[0]
            self._pending = effective or command
            if self._matches(self._pending):
                self._accept(self._pending)
                self._pending = None
            if command.generation != self.policy.generation:
                self._requested = True

    def _accept(self, command: Command) -> None:
        self.transport_error = None
        self._confirmed = command
        self._confirmed_intent = self.policy.intent_revision
        self.policy.accepted(command)

    def _matches(self, command: Command) -> bool:
        if (
            command.generation != self.policy.generation
            or self.policy.light_on != command.on
        ):
            return False
        if not command.on:
            return True
        if command.brightness is not None and (
            self.policy.brightness is None
            or abs(self.policy.brightness - command.brightness) > 1
        ):
            return False
        return command.kelvin is None or (
            self.policy.kelvin is not None
            and abs(self.policy.kelvin - command.kelvin) <= COLOR_TOLERANCE_KELVIN
        )

    async def close(self) -> None:
        """Stop transport and make a bounded final save of unsaved manual intent."""
        self._closed = True
        self.policy.invalidate()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        try:
            async with asyncio.timeout(5):
                await self._save(force=True)
        except TimeoutError:
            self.storage_error = "Timed out saving manual state during shutdown"
        self._changed()
