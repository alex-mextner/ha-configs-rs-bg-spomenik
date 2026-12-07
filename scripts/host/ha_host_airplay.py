# Copyright (C) 2026 alex-mextner
"""Bounded asynchronous AirPlay admission behind the authenticated host route."""

from __future__ import annotations

import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ha_youtube_cast import CastRejected, reject
from ha_youtube_cast_backend import private_json
from ha_youtube_cast_runtime import write_private_json

if TYPE_CHECKING:
    from collections.abc import Callable

SESSION_ID = re.compile(r"[0-9a-f]{16}")
TERMINAL = frozenset({"cancelled", "failed", "stopped", "superseded"})
ALL_STATES = TERMINAL | {"pending", "playing"}
TOMBSTONE_TTL = 3600.0
MAX_SESSIONS = 256
CONTROL_TIMEOUT = 2.5
ACTIVATION_TIMEOUT = 120.0
SETTLEMENT_TIMEOUT = 10.0
PROOF_GRACE = 20.0


@dataclass(frozen=True)
class AirplayTiming:
    """Keep deadline clocks and bounded cleanup waiting injectable together."""

    wall_clock: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    pause: Callable[[float], None] = time.sleep


@dataclass
class _Session:
    session_id: str
    lease: str
    coordinator: Any
    deadline: float
    proof_deadline: float | None = None


class AirplayBridge:
    """Keep a native session's one admission distinct from later HTTP delivery."""

    def __init__(
        self,
        coordinator_factory: Callable[[], Any],
        state_path: Path,
        *,
        launch: Callable[[Callable[[], None]], Any] | None = None,
        timing: AirplayTiming | None = None,
    ) -> None:
        """Load private revocations without creating an actor or background worker."""
        self._factory = coordinator_factory
        self._path = Path(state_path)
        timing = timing or AirplayTiming()
        self._clock, self._monotonic = timing.wall_clock, timing.monotonic
        self._pause = timing.pause
        self._launch = launch
        self._executor = None
        self._lock = threading.RLock()
        self._active = None
        self._closed = self._state_failed = False
        self._records = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not os.path.lexists(self._path):
            return {}
        try:
            value = private_json(self._path)
            records = value.get("sessions")
            if (
                value.get("version") != 1
                or not isinstance(records, dict)
                or len(records) > MAX_SESSIONS
            ):
                reject("airplay_state_invalid")
            recovered = {}
            for identity, row in records.items():
                self._validate_record(identity, row)
                if row["until"] > self._clock():
                    # A process restart cannot resume or reacquire an in-flight nonce.
                    recovered[identity] = {
                        "until": row["until"],
                        "status": row["status"]
                        if row["status"] in TERMINAL
                        else "cancelled",
                    }
            if recovered != records:
                write_private_json(self._path, {"version": 1, "sessions": recovered})
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            # A damaged feature journal must not disable unrelated host routes.
            # Keep the original bytes for recovery and deny every AirPlay action.
            self._state_failed = True
            return {}
        return recovered

    @staticmethod
    def _validate_record(identity: Any, row: Any) -> None:
        if (
            not isinstance(identity, str)
            or not SESSION_ID.fullmatch(identity)
            or not isinstance(row, dict)
        ):
            reject("airplay_state_invalid")
        expiry = row.get("until")
        if set(row) != {"until", "status"} or row.get("status") not in ALL_STATES:
            reject("airplay_state_invalid")
        if type(expiry) not in {int, float} or not math.isfinite(expiry) or expiry <= 0:
            reject("airplay_state_invalid")

    def _save(self) -> None:
        try:
            write_private_json(self._path, {"version": 1, "sessions": self._records})
        except (OSError, ValueError, TypeError) as error:
            self._state_failed = True
            message = "airplay_state_unavailable"
            raise CastRejected(message) from error

    def _prune(self) -> None:
        active = self._active.session_id if self._active else None
        now = self._clock()
        self._records = {
            identity: row
            for identity, row in self._records.items()
            if row["until"] > now or identity == active
        }

    def _room(self, session_id: str) -> None:
        self._prune()
        if session_id not in self._records and len(self._records) >= MAX_SESSIONS:
            reject("airplay_tombstone_capacity")

    def _record(self, session_id: str, status: str) -> None:
        self._room(session_id)
        self._records[session_id] = {
            "status": status,
            "until": self._clock() + TOMBSTONE_TTL,
        }
        self._save()

    def _reply(self, session_id: str) -> dict[str, str]:
        return {
            "status": self._records.get(session_id, {}).get("status", "cancelled"),
            "session_id": session_id,
        }

    def _current(self, session: _Session) -> bool:
        return (
            not self._closed
            and not self._state_failed
            and self._active is session
            and self._records.get(session.session_id, {}).get("status") not in TERMINAL
        )

    def _submit(self, callback: Callable[[], None]) -> None:
        if self._launch is not None:
            self._launch(callback)
            return
        with self._lock:
            if self._executor is None:
                # Admissions are bounded by the durable 256-entry ledger. Only two
                # jobs can run, and cancelled queued jobs check identity before actors.
                self._executor = ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="ha-airplay"
                )
            self._executor.submit(callback)

    def _cancel(self, session: _Session, status: str = "cancelled") -> None:
        self._active = None
        try:
            self._record(session.session_id, status)
        finally:
            # Even a failed fsync must fence in-process activation before returning.
            session.coordinator.cancel_airplay(session.session_id, session.lease)

    def _settle(self, session: _Session) -> None:
        expires = self._monotonic() + SETTLEMENT_TIMEOUT
        for _attempt in range(10):
            remaining = expires - self._monotonic()
            if remaining <= 0:
                return
            deadline = self._monotonic() + min(CONTROL_TIMEOUT, remaining)
            try:
                status = session.coordinator.settle_airplay(
                    session.session_id, session.lease, deadline
                )
            except CastRejected:
                return
            except OSError:
                status = "pending"
            except Exception:  # noqa: BLE001 - a revoked session never reacquires.
                return
            if status != "pending":
                return
            remaining = expires - self._monotonic()
            if remaining > 0:
                self._pause(min(1.0, remaining))

    def _activate(self, session: _Session) -> None:
        with self._lock:
            if not self._current(session):
                return
        try:
            if self._monotonic() >= session.deadline:
                reject("airplay_activation_deadline")
            session.coordinator.activate_airplay(
                session.session_id, session.lease, session.deadline
            )
            with self._lock:
                if self._current(session):
                    session.proof_deadline = self._monotonic() + PROOF_GRACE
        except Exception:  # noqa: BLE001 - never reacquire a failed native session.
            with self._lock:
                if self._current(session):
                    self._cancel(session, "failed")
            self._settle(session)

    def _reserve(self, session_id: str, url: str) -> _Session:
        # Persist before local reservation: a crash never turns this same nonce
        # into a fresh admission. A reservation itself performs no native actors.
        self._record(session_id, "pending")
        try:
            coordinator = self._factory()
            lease = coordinator.reserve_airplay(session_id, url)
            session = _Session(
                session_id, lease, coordinator, self._monotonic() + ACTIVATION_TIMEOUT
            )
        except Exception:
            self._record(session_id, "failed")
            raise
        self._active = session
        return session

    def _queue_settlement(self, session: _Session) -> None:
        try:
            self._submit(lambda: self._settle(session))
        except RuntimeError:
            # A closing executor cannot restore the already fenced admission.
            return

    def _start(self, session_id: str, url: str) -> dict[str, str]:
        previous = None
        try:
            with self._lock:
                if self._closed or self._state_failed:
                    reject("airplay_closed")
                self._room(session_id)
                if session_id in self._records:
                    return self._reply(session_id)
                previous = self._active
                if previous is not None:
                    self._cancel(previous)
                session = self._reserve(session_id, url)
        finally:
            if previous is not None:
                self._queue_settlement(previous)
        try:
            self._submit(lambda: self._activate(session))
        except Exception:
            with self._lock:
                if self._current(session):
                    self._cancel(session, "failed")
            raise
        with self._lock:
            return self._reply(session_id)

    def _stop(self, session_id: str) -> dict[str, str]:
        session = None
        with self._lock:
            self._room(session_id)
            if (
                session_id in self._records
                and self._records[session_id]["status"] in TERMINAL
            ):
                return self._reply(session_id)
            if self._active is not None and self._active.session_id == session_id:
                session = self._active
                self._cancel(session)
            else:
                # Unknown stop is a durable revocation; it never constructs a
                # coordinator, probes media, or wakes any household device.
                self._record(session_id, "cancelled")
            response = self._reply(session_id)
        if session is not None:
            self._queue_settlement(session)
        return response

    def _perform_control(self, session: _Session, operation: str) -> str:
        deadline = self._monotonic() + CONTROL_TIMEOUT
        try:
            status = (
                session.coordinator.observe_airplay(
                    session.session_id, session.lease, deadline
                )
                if operation == "status"
                else session.coordinator.control_airplay(
                    session.session_id, session.lease, operation, deadline
                )
            )
        except CastRejected as error:
            return (
                "pending"
                if str(error) == "power_observation_unavailable"
                else "cancelled"
            )
        except Exception:  # noqa: BLE001 - uncertain transport cannot retain admission.
            return "failed"
        if not isinstance(status, str) or status not in {
            "pending",
            "playing",
            "cancelled",
        }:
            return "failed"
        return status

    def _record_control(self, session: _Session, status: str) -> bool:
        if (
            status == "pending"
            and session.proof_deadline is not None
            and self._monotonic() >= session.proof_deadline
        ):
            status = "failed"
        if status in {"cancelled", "failed"}:
            self._cancel(session, status)
            return True
        if status == "playing":
            session.proof_deadline = None
        if self._records[session.session_id]["status"] != status:
            self._record(session.session_id, status)
        return False

    def _control(self, session_id: str, operation: str) -> dict[str, str]:
        with self._lock:
            session = self._active
            if (
                session is None
                or session.session_id != session_id
                or not self._current(session)
            ):
                return self._reply(session_id)
        status = self._perform_control(session, operation)
        with self._lock:
            if not self._current(session):
                return self._reply(session_id)
            cancelled = self._record_control(session, status)
            response = self._reply(session_id)
        if cancelled:
            self._queue_settlement(session)
        return response

    @staticmethod
    def _validate(payload: Any) -> tuple[str, str]:
        if not isinstance(payload, dict):
            reject("invalid_airplay_action")
        operation, session_id = payload.get("operation"), payload.get("session_id")
        if not isinstance(operation, str) or operation not in {
            "start",
            "pause",
            "resume",
            "stop",
            "status",
        }:
            reject("invalid_airplay_action")
        if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
            reject("invalid_airplay_action")
        keys = (
            {"operation", "session_id", "url"}
            if operation == "start"
            else {"operation", "session_id"}
        )
        if set(payload) != keys:
            reject("invalid_airplay_action")
        if operation == "start" and payload["url"] not in {
            f"http://127.0.0.1:8798/airplay/{session_id}.ts",
            f"http://127.0.0.1:8798/airplay/{session_id}.flv",
        }:
            reject("invalid_airplay_url")
        return operation, session_id

    def action(self, payload: Any) -> dict[str, str]:
        """Validate the strict authenticated route body before any coordinator work."""
        operation, session_id = self._validate(payload)
        with self._lock:
            if self._state_failed:
                reject("airplay_state_unavailable")
        if operation == "start":
            return self._start(session_id, payload["url"])
        if operation == "stop":
            return self._stop(session_id)
        return self._control(session_id, operation)

    def close(self) -> None:
        """Fence pending activation durably without waiting for its power operation."""
        with self._lock:
            if self._closed:
                return
            session = self._active
            self._closed = True
            if session is not None:
                self._cancel(session)
        if session is not None:
            self._queue_settlement(session)
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=False)
