# Copyright (C) 2026 alex-mextner
"""Guard AirPlay delivery with the same durable media and HA power authority."""

from __future__ import annotations

import math
import re
from typing import Any
from uuid import uuid4

from ha_youtube_cast import CastRequest, reject
from ha_youtube_cast_backend import canonical_uuid, digest
from ha_youtube_cast_power import remaining

SESSION_ID = re.compile(r"[0-9a-f]{16}")
AIRPLAY_ORIGIN = "http://127.0.0.1:8798/airplay/"


def airplay_request(session_id: str, url: str) -> dict[str, str]:
    """Only the relay's exact loopback transport is admissible."""
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        reject("airplay_session_invalid")
    admitted = {AIRPLAY_ORIGIN + session_id + suffix for suffix in (".ts", ".flv")}
    if not isinstance(url, str) or url not in admitted:
        reject("airplay_url_invalid")
    return {"session_id": session_id, "url": url}


def airplay_open_parameters(session_id: str, url: str) -> dict[str, Any]:
    """Open the exact admitted media through Kodi's supported playlist properties."""
    request = airplay_request(session_id, url)
    return {
        "item": {"file": request["url"].rsplit(".", 1)[0] + ".m3u"},
        "options": {"repeat": "off"},
    }


def _has_native_video(properties: Any) -> bool:
    """Require native video properties before reporting that mirroring is playing."""
    if not isinstance(properties, dict):
        return False
    stream = properties.get("currentvideostream")
    if not isinstance(stream, dict) or stream.get("codec") not in ("h264", "avc1"):
        return False
    if any(
        type(value) is not int or value <= 0
        for value in (stream.get("width"), stream.get("height"))
    ):
        return False
    speed = properties.get("speed")
    return type(speed) in (int, float) and math.isfinite(speed) and speed >= 0


class AirplayIntent:
    """Use shared media and power authority with a distinct AirPlay owner."""

    def _airplay_matches(self, session_id: str, lease: str) -> bool:
        return bool(
            self.record
            and self.record["owner"] == "airplay"
            and self.record["lease"] == lease
            and self.record["request"]["session_id"] == session_id
            and self.record["phase"] != "cancelled"
        )

    def _require_airplay(self, session_id: str, lease: str, deadline: float) -> None:
        remaining(deadline)
        if not self.ready() or not self._airplay_matches(session_id, lease):
            reject("media_intent_changed")

    def reserve_airplay(self, session_id: str, url: str) -> str:
        """Fence older media immediately, before any background power or native read."""
        request = airplay_request(session_id, url)
        if not self.ready():
            reject("backend_not_ready")
        preparation = self.fireplace_identity()
        with self.lock:
            if not self.ready():
                reject("backend_not_ready")
            if self.record and self.record.get("request") == request:
                reject("airplay_session_replayed")
            previous = None
            if self.record and self.record["owner"] == "cast":
                previous = CastRequest(**self.record["request"])
            deliveries = self._deliveries()
            lease = str(uuid4())
            self.record = {
                "version": self.state_version,
                "owner": "airplay",
                "lease": lease,
                "request": request,
                "revision": "unobserved",
                "baseline": None,
                "phase": "reserved",
                "hashes": [],
                "ended_hash": None,
                "deliveries": deliveries,
            }
            self._airplay_admissions = {lease: (preparation, previous)}
            self._airplay_controls = {}
            self._save()
            return lease

    def _claim_airplay(self, session_id: str, lease: str, deadline: float) -> tuple:
        with self.lock:
            self._require_airplay(session_id, lease, deadline)
            if self.record["phase"] != "reserved":
                reject("airplay_already_dispatched")
            admission = self._airplay_admissions.get(lease, (None, None))
        power = self._explicit_snapshot(deadline)
        if power.target is False or power.error is not None:
            reject("power_not_ready")
        baseline = self._native_hash(deadline, running=power.kodi_on)
        with self.lock:
            self._require_airplay(session_id, lease, deadline)
            if self.record["phase"] != "reserved":
                reject("airplay_already_dispatched")
            self.record.update(
                revision=power.revision, baseline=baseline, phase="claimed"
            )
            self._save()
        return admission

    def _may_wake_airplay(self, session_id: str, lease: str, deadline: float) -> bool:
        with self.lock:
            self._require_airplay(session_id, lease, deadline)
            power = self._power(deadline)
            self._baseline(power, deadline)
            return True

    def activate_airplay(self, session_id: str, lease: str, deadline: float) -> None:
        """Prepare one explicit session, then revalidate immediately before Open."""
        preparation, previous = self._claim_airplay(session_id, lease, deadline)
        self.cancel_fireplace(preparation)
        if previous is not None and self.cancel_cast is not None:
            self.cancel_cast(previous)
        with self.lock:
            self._require_airplay(session_id, lease, deadline)
            power = self._power(deadline)
            self._baseline(power, deadline)
        if not power.ready:
            power = self.power.wake_if_current(
                power.revision,
                deadline,
                may_dispatch=lambda: self._may_wake_airplay(
                    session_id, lease, deadline
                ),
            )
        with self.lock:
            self._require_airplay(session_id, lease, deadline)
            self.record.update(revision=power.revision, phase="ready")
            self._save()
            self._open_airplay(session_id, lease, deadline)

    def _open_airplay(self, session_id: str, lease: str, deadline: float) -> None:
        self._require_airplay(session_id, lease, deadline)
        power = self._power(deadline)
        if not power.ready or self.record["phase"] != "ready":
            reject("power_not_ready")
        self._baseline(power, deadline)
        self._power(deadline)
        self._baseline(power, deadline)
        request = self.record["request"]
        self.record.update(phase="opening", hashes=[digest(request["url"])])
        self._remember_delivery(
            "airplay", request, lease, power.revision, self.record["hashes"]
        )
        self.raw_rpc(
            "Player.Open",
            airplay_open_parameters(session_id, request["url"]),
            deadline,
        )

    def cancel_airplay(self, session_id: str, lease: str) -> None:
        """Revoke a pending or delivered session without dispatching native actors."""
        with self.lock:
            if self._airplay_matches(session_id, lease):
                self.record.update(owner="none", phase="cancelled", ended_hash=None)
                self._save()
            getattr(self, "_airplay_admissions", {}).pop(lease, None)
            self._airplay_controls.pop(lease, None)

    def _airplay_delivery(self, session_id: str, lease: str) -> dict[str, Any] | None:
        return next(
            (
                row
                for row in self._deliveries()
                if row["owner"] == "airplay"
                and row["lease"] == lease
                and row["request"]["session_id"] == session_id
            ),
            None,
        )

    def _observe_airplay_file(
        self, session_id: str, lease: str, actual: str | None
    ) -> str:
        row = self._airplay_delivery(session_id, lease)
        if row is None:
            reject("media_intent_changed")
        if actual in row["hashes"]:
            if not row["matched"]:
                row.update(matched=True, phase="observed")
                self.record["deliveries"] = [
                    item
                    for item in self._deliveries()
                    if item is row or not item["matched"] or actual in item["hashes"]
                ]
                self._save()
            return "playing"
        if row["matched"] or (actual is not None and actual != self.record["baseline"]):
            self.cancel_airplay(session_id, lease)
            return "cancelled"
        return "pending"

    def observe_airplay(self, session_id: str, lease: str, deadline: float) -> str:
        """Read only while the caller polls its active session; never reopen media."""
        with self.lock:
            self._require_airplay(session_id, lease, deadline)
            if self.record["phase"] == "reserved":
                return "pending"
            power = self._power(deadline)
            if self.record["phase"] != "opening" or not power.ready:
                return "pending"
            state = self._observe_airplay_file(
                session_id, lease, self._native_hash(deadline)
            )
            if state != "playing":
                return state
            properties = self.raw_rpc(
                "Player.GetProperties",
                {"playerid": 1, "properties": ["speed", "currentvideostream"]},
                deadline,
            )
            if not _has_native_video(properties):
                return "pending"
            return self._apply_airplay_control(session_id, lease, deadline)

    def control_airplay(
        self, session_id: str, lease: str, operation: str, deadline: float
    ) -> str:
        """Retain the latest pause/resume until this exact native URL is available."""
        if operation not in {"pause", "resume"}:
            reject("airplay_operation_invalid")
        with self.lock:
            self._require_airplay(session_id, lease, deadline)
            self._airplay_controls[lease] = operation
            if self.record["phase"] != "opening":
                return "pending"
            power = self._power(deadline)
            if not power.ready:
                return "pending"
            state = self._observe_airplay_file(
                session_id, lease, self._native_hash(deadline)
            )
            if state == "cancelled":
                reject("native_owner_changed")
            if state != "playing":
                return state
            return self._apply_airplay_control(session_id, lease, deadline)

    def _apply_airplay_control(
        self, session_id: str, lease: str, deadline: float
    ) -> str:
        """Dispatch one retained control only under the caller's shared actor lock."""
        operation = self._airplay_controls.get(lease)
        if operation is None:
            return "playing"
        self._require_airplay(session_id, lease, deadline)
        if not self._power(deadline).ready:
            return "pending"
        expected = digest(self.record["request"]["url"])
        if self._native_hash(deadline) != expected:
            reject("native_owner_changed")
        self._power(deadline)
        if self._native_hash(deadline) != expected:
            reject("native_owner_changed")
        self.raw_rpc(
            "Player.PlayPause",
            {"playerid": 1, "play": operation == "resume"},
            deadline,
        )
        self._airplay_controls.pop(lease, None)
        return "playing"

    def settle_airplay(self, session_id: str, lease: str, deadline: float) -> str:
        """Stop only a dispatched URL from this session, even after newer admission."""
        canonical_uuid(lease)
        remaining(deadline)
        with self.lock:
            if not self.ready():
                reject("backend_not_ready")
            row = self._airplay_delivery(session_id, lease)
            if row is None:
                return "stopped"
            actual = self._native_hash(deadline)
            if actual not in row["hashes"]:
                if not row["matched"]:
                    return "pending"
                self.confirmed_stop_baseline(row, actual)
                self._retire_delivery(row)
                return "stopped" if actual is None else "superseded"
            row.update(matched=True, phase="stopping")
            self._save()
            if self._native_hash(deadline) not in row["hashes"]:
                reject("native_owner_changed")
            self.raw_rpc("Player.Stop", {"playerid": 1}, deadline)
            actual = self._native_hash(deadline)
            if actual in row["hashes"]:
                return "pending"
            self.confirmed_stop_baseline(row, actual)
            self._retire_delivery(row)
            return "stopped" if actual is None else "superseded"
