#!/usr/bin/env python3
# Copyright (c) 2026 Alex Mextner
"""Shared agent subscription adapter for the existing plant recovery policy."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Iterator

from ha_smart_home_common import atomic_json, durable_delivery, protocol_v1

SOURCE = "plant-sensors"
LOG = logging.getLogger("plant_sensor_recovery")
BROKER = str(Path.home() / ".local/bin/agent-sub")
LOSS_REASONS = {
    "process_exited",
    "subscription_released",
    "authority_vacant_after_restart",
}


@contextmanager
def loss_lock(root: Path) -> Iterator[None]:
    """Serialize only loss read/modify/write; never hold it over native IPC."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        root / "subscriber-loss.lock",
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            message = "untrusted_plant_loss_lock"
            raise PermissionError(message)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def read_loss(root: Path) -> dict:
    """Keep damaged evidence for diagnosis and accept retained native redelivery."""
    path = root / "subscriber-loss.json"
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError):
        value = None
    if isinstance(value, dict):
        return value
    path.replace(root / ("subscriber-loss.corrupt-" + uuid.uuid4().hex))
    LOG.warning("Corrupt plant subscriber loss quarantined")
    return {}


class LocalBackend(Protocol):
    """Keep the existing sensor operations and legacy process reconciliation."""

    root: Path
    remote_host: str

    def observe(self) -> dict:
        """Read the established reliability contract."""
        ...

    def refresh(self) -> dict:
        """Request the existing bounded physical refresh."""
        ...

    def restart_bridge(self) -> dict:
        """Restart only the dedicated bridge under the old domain policy."""
        ...

    def reconcile(self, incident: dict) -> dict:
        """Reconcile a worker started by a pre-migration version."""
        ...


class SharedBackend:
    """Keep deterministic sensor operations in their existing implementation."""

    def __init__(self, local: LocalBackend) -> None:
        """Delegate domain effects without creating a second ownership registry."""
        self.local = local

    def observe(self) -> dict:
        """Keep the sensor observation policy unchanged."""
        return self.local.observe()

    def refresh(self) -> dict:
        """Keep the existing deterministic refresh unchanged."""
        return self.local.refresh()

    def restart_bridge(self) -> dict:
        """Keep the existing dedicated bridge recovery unchanged."""
        return self.local.restart_bridge()

    def event_path(self, incident: dict) -> Path:
        """Resolve only an existing domain's bounded incident identity."""
        identity = incident.get("id")
        if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{20}", identity):
            message = "invalid_plant_incident"
            raise ValueError(message)
        revision = incident.get("subscription_revision")
        suffix = (
            "-" + hashlib.sha256(revision.encode()).hexdigest()[:20] if revision else ""
        )
        return (
            self.local.root
            / "incidents"
            / identity
            / ("subscription-event" + suffix + ".json")
        )

    def apply_loss(self, incident: dict) -> bool:
        """Consume only shared positive-death evidence matching this delivery."""
        with loss_lock(self.local.root):
            loss = read_loss(self.local.root)
        receipt = incident.get("launch_receipt", {})
        if (
            loss.get("source") == SOURCE
            and loss.get("reason") in LOSS_REASONS
            and loss.get("subscriber_id")
            and loss.get("subscriber_id") == receipt.get("subscriber_id")
            and isinstance(loss.get("event_id"), str)
        ):
            changed = incident.get("subscription_revision") != loss["event_id"]
            incident["subscription_revision"] = loss["event_id"]
            incident["subscription_native_ack"] = loss.get("native_ack_required", True)
            return changed
        return False

    def prepare_event(
        self, path: Path, incident: dict, observation: dict
    ) -> dict | None:
        """Preserve a legacy worker before creating the shared immutable event."""
        if not path.exists():
            legacy = (
                self.local.reconcile(incident)
                if not incident.get("subscription_revision")
                else {"status": "not_started"}
            )
            # Preserve an active or ambiguous old worker, and explicit cancellation.
            # Only authoritative absence permits migration to the shared source.
            if legacy.get("status") not in {"not_started", "resume_available"}:
                return legacy
            event = {
                "event_id": "plant:"
                + incident["id"]
                + ":"
                + hashlib.sha256(path.name.encode()).hexdigest()[:20],
                "source": SOURCE,
                "incident_id": incident["id"],
                "phase": "updated"
                if incident.get("subscription_revision")
                else "opened",
                "observed_at": datetime.fromtimestamp(
                    incident["started_at"], UTC
                ).isoformat(),
                "kind": "plant_sensor_measurement",
                "payload": {
                    "host": self.local.remote_host,
                    "started_at": incident["started_at"],
                    "evidence": observation,
                    "attempted_actions": incident.get("actions", []),
                    "current_state": str(self.local.root / "state.json"),
                    "report_path": str(path.parent / "report.md"),
                    "subscriber_loss": incident.get("subscription_revision"),
                },
            }
            atomic_json(path, event)
        return None

    def launch(self, incident: dict, observation: dict) -> dict:
        """Publish once to the shared native lifecycle, preserving immutable retries."""
        self.apply_loss(incident)
        path = self.event_path(incident)
        legacy = self.prepare_event(path, incident, observation)
        if legacy:
            return legacy
        event = json.loads(path.read_text())
        receipt_path = path.with_suffix(".receipt.json")
        prior = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
        argv = (
            [BROKER, "status", "--source", SOURCE, "--event-id", event["event_id"]]
            if durable_delivery(prior, SOURCE, event["event_id"])
            else [
                BROKER,
                "publish",
                "--source",
                SOURCE,
                "--event-file",
                str(path),
                "--launch-profile",
                SOURCE,
            ]
        )
        result = subprocess.run(  # noqa: S603 - fixed trusted broker and scoped arguments.
            argv,
            text=True,
            capture_output=True,
            check=True,
            timeout=110,
        )
        receipt = json.loads(result.stdout)
        if not isinstance(receipt, dict):
            message = "invalid_subscription_receipt"
            raise TypeError(message)
        native_status = (
            receipt.get("status")
            if durable_delivery(receipt, SOURCE, event["event_id"])
            else "unknown"
        )
        if durable_delivery(receipt, SOURCE, event["event_id"]):
            atomic_json(receipt_path, receipt)
            if incident.get("subscription_revision") and incident.get(
                "subscription_native_ack", True
            ):
                acknowledge_loss(incident["subscription_revision"], self.local.root)
        return {
            **receipt,
            "subscription_status": native_status,
            "status": "started" if native_status == "delivered" else "pending",
        }

    def reconcile(self, incident: dict) -> dict:
        """Observe admitted work; keep uncertain publication under domain backoff."""
        if self.apply_loss(incident):
            # Positive loss gets one immediate revision. A failed admission then
            # resumes the existing controller's bounded producer retry schedule.
            incident["launch_retry_at"] = time.time() + 300
            return self.launch(incident, incident.get("evidence", {}))
        path = self.event_path(incident)
        receipt_path = path.with_suffix(".receipt.json")
        prior = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
        event = json.loads(path.read_text()) if path.exists() else {}
        if durable_delivery(prior, SOURCE, event.get("event_id")):
            return self.launch(incident, incident.get("evidence", {}))
        return (
            {"status": "not_started"}
            if path.exists()
            else self.local.reconcile(incident)
        )

    def acknowledge_closed(self, result: dict) -> None:
        """Acknowledge loss without a new launch when fresh domain health permits."""
        if result.get("status") == "healthy":
            with loss_lock(self.local.root):
                event = read_loss(self.local.root)
            if (
                event.get("source") == SOURCE
                and isinstance(event.get("event_id"), str)
                and event.get("native_ack_required", True)
                and not event.get("acknowledged")
            ):
                acknowledge_loss(event["event_id"], self.local.root)


def startup_loss(event: dict, root: Path) -> dict | None:
    """Reconcile pre-watch shared work only after authoritative startup vacancy."""
    if (
        not protocol_v1(event)
        or event.get("loss_pending") is not False
        or event.get("native_state") != "vacant"
        or event.get("source") != SOURCE
        or not isinstance(event.get("authority_id"), str)
        or not event["authority_id"]
        or not isinstance(event.get("revision"), str)
        or not event["revision"]
    ):
        return None
    try:
        state = json.loads((root / "state.json").read_text())
        incident = state.get("incidents", {}).get(state.get("active"), {})
        receipt = incident.get("launch_receipt", {})
    except (OSError, ValueError, AttributeError):
        return None
    if (
        not protocol_v1(receipt)
        or receipt.get("source") != SOURCE
        or receipt.get("durable") is not True
        or receipt.get("subscription_status") != "delivered"
        or not receipt.get("subscriber_id")
    ):
        return None
    value = json.dumps(
        [event["authority_id"], event["revision"], incident.get("id")]
    ).encode()
    return {
        "type": "subscriber_lost",
        "source": SOURCE,
        "reason": "authority_vacant_after_restart",
        "subscriber_id": receipt["subscriber_id"],
        "event_id": "startup:" + hashlib.sha256(value).hexdigest(),
        "native_ack_required": False,
    }


def acknowledge_loss(event_id: str, root: Path) -> bool:
    """Keep an ambiguous ack retryable; never turn it into a sensor failure."""
    try:
        path = root / "subscriber-loss.json"
        with loss_lock(root):
            before = read_loss(root)
        if before.get("event_id") == event_id and before.get("acknowledged"):
            return True
        response = subprocess.run(  # noqa: S603 - fixed shared acknowledgement command.
            [BROKER, "watch-ack", "--source", SOURCE, "--event-id", event_id],
            check=True,
            capture_output=True,
            text=True,
            timeout=12,
        )
        receipt = json.loads(response.stdout)
        if (
            not protocol_v1(receipt)
            or receipt.get("status") != "acknowledged"
            or receipt.get("source") != SOURCE
            or receipt.get("event_id") != event_id
        ):
            LOG.warning("Subscriber acknowledgement deferred")
            return False
        with loss_lock(root):
            current = read_loss(root)
            if current.get("event_id") == event_id:
                atomic_json(
                    path,
                    {**current, "acknowledged": True, "acknowledged_at": time.time()},
                )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        LOG.warning("Subscriber acknowledgement pending: %s", type(error).__name__)
        return False
    else:
        return True


def process_watch_line(
    line: str, root: Path, local: object, backend: SharedBackend
) -> None:
    """Reconcile one retained subscriber loss without blocking malformed records."""
    from ha_plant_sensor_recovery import (  # noqa: PLC0415 - avoids circular host/probe imports.
        Controller,
    )

    try:
        event = json.loads(line)
    except ValueError:
        LOG.warning("Malformed shared watch record ignored")
        return
    if not protocol_v1(event):
        return
    if event.get("type") == "ready":
        event = startup_loss(event, root) or {}
    if (
        event.get("type") != "subscriber_lost"
        or event.get("source") != SOURCE
        or event.get("reason") not in LOSS_REASONS
    ):
        return
    # This is a read-only source observation, not a fresh ADC measurement.
    # The existing controller retains every threshold and remedy count.
    try:
        with loss_lock(root):
            prior = read_loss(root)
            if prior.get("event_id") == event.get("event_id") and prior.get(
                "acknowledged"
            ):
                return
            atomic_json(root / "subscriber-loss.json", event)
        result = Controller(root / "state.json", backend).tick(
            local.observe(), time.time()
        )
        backend.acknowledge_closed(result)
        LOG.info("Subscriber loss reconciled: %s", result.get("status"))
    except (
        OSError,
        ValueError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        LOG.warning("Subscriber loss pending: %s", type(error).__name__)
        # Shared watch redelivers this retained loss on its concrete retry
        # deadline. No new scan or agent ownership loop exists here.


def watch() -> None:
    """React to shared subscriber death using a fresh ordinary plant observation."""
    from ha_plant_sensor_recovery import (  # noqa: PLC0415 - avoids a circular host/probe dependency.
        STATE_ROOT,
        SystemBackend,
        configure_logging,
    )

    configure_logging()
    local = SystemBackend(STATE_ROOT)
    backend = SharedBackend(local)
    process = subprocess.Popen(  # noqa: S603 - fixed trusted event subscription, no shell.
        [BROKER, "watch", "--source", SOURCE, "--launch-profile", SOURCE],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        for line in process.stdout:
            process_watch_line(line, STATE_ROOT, local, backend)
        message = "shared_subscription_watch_ended"
        raise RuntimeError(message)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)


if __name__ == "__main__":
    watch()
