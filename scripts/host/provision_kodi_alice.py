#!/usr/bin/env python3
"""
Provision two Alice voice scenarios using the installed Yandex session.

The default is a read-only plan. Writes require --apply. No scenario is executed,
no device is controlled, and Home Assistant storage is only read.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import importlib
import importlib.util
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

TARGETS = (
    ("script.kodi_movie_on_projector", "Запусти фильм на проекторе"),
    ("script.kodi_series_on_projector", "Запусти сериал на проекторе"),
)
BASE = "https://iot.quasar.yandex.ru"
CREATE_URL = BASE + "/m/v4/user/scenarios"
# Exact reviewed native implementations share the guarded dispatch boundary.
NATIVE_SESSION_SHA256 = frozenset(
    {
        "6fca94784f47ccc6007f6dcb7bd4d7b64c202f6ca9a77b7f02b68a3d7f8fb4af",
        "96c097da9edda6dbddc23e7ea01c67b524bd5f3ae1ec190ac08126f462f0123f",
    }
)
SEMANTIC_KEYS = (
    "name",
    "icon",
    "is_active",
    "triggers",
    "steps",
    "effective_time",
    "settings",
)


class ProvisionError(RuntimeError):
    """A safe, credential-free error label for the operator."""


class CreateRejectedError(ProvisionError):
    """An explicit authorization refusal that cannot have created a scenario."""

    def __init__(self, http_status: int) -> None:
        """Retain only the observed status and a fixed public failure label."""
        super().__init__("scenario_create_rejected")
        self.http_status = http_status


class ScenarioAlreadyPresentError(ProvisionError):
    """Stop dispatch after a fresh exact owner definition is reconciled."""

    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        """Carry the already verified readback without treating it as a write."""
        super().__init__("scenario_already_present")
        self.rows = rows


def require(condition: Any, label: str) -> None:
    """Reject a failed precondition with a credential-free error label."""
    if not condition:
        raise ProvisionError(label)


def digest(value: Any) -> str:
    """Hash a deterministic JSON representation."""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def clean(value: Any) -> Any:
    """Remove server-generated slot metadata without changing owner settings."""
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items() if k != "slot_options"}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def semantic(scenario: dict[str, Any]) -> dict[str, Any]:
    """Select scenario fields whose preservation must be verified."""
    return clean({key: scenario[key] for key in SEMANTIC_KEYS if key in scenario})


def normalized(value: Any) -> str:
    """Normalize a voice phrase for conflict detection."""
    return " ".join(str(value).casefold().split()).rstrip(".!?")


def voice_phrases(scenario: dict[str, Any]) -> set[str]:
    """Extract normalized voice triggers from a scenario."""
    return {
        normalized(item.get("trigger", {}).get("value", ""))
        for item in scenario.get("triggers", [])
        if item.get("trigger", {}).get("type") == "scenario.trigger.voice"
    }


def scenario_payload(phrase: str, device_id: str) -> dict[str, Any]:
    """Build one exact voice trigger and one script action."""
    return {
        "name": phrase,
        "icon": "home",
        "triggers": [{"trigger": {"type": "scenario.trigger.voice", "value": phrase}}],
        "steps": [
            {
                "type": "scenarios.steps.actions.v2",
                "parameters": {
                    "items": [
                        {
                            "id": device_id,
                            "type": "step.action.item.device",
                            "value": {
                                "id": device_id,
                                "item_type": "device",
                                "capabilities": [
                                    {
                                        "type": "devices.capabilities.on_off",
                                        "state": {"instance": "on", "value": True},
                                    }
                                ],
                            },
                        }
                    ]
                },
            }
        ],
    }


def resolve_devices(
    devices: list[dict[str, Any]], binding: dict[str, Any] | None
) -> dict[str, str]:
    """Match exact installation-scoped aliases under the intended provider."""
    require(isinstance(binding, dict), "installation_binding_required")
    provider = binding.get("provider", {})
    skill_id = provider.get("skill_id")
    exports = binding.get("exports", [])
    aliases = {row["script_id"]: row["entity_id"] for row in exports}
    require(
        isinstance(skill_id, str)
        and skill_id
        and set(aliases) == {script for script, _phrase in TARGETS}
        and len(set(aliases.values())) == len(TARGETS),
        "installation_binding_invalid",
    )
    resolved = {}
    for script, _phrase in TARGETS:
        matches = [
            row
            for row in devices
            if row.get("external_id") == aliases[script]
            and row.get("skill_id") == skill_id
        ]
        require(matches, "device_not_exported:" + script)
        require(len(matches) == 1, "device_identity_ambiguous:" + script)
        row = matches[0]
        require(isinstance(row.get("id"), str) and row["id"], "device_id_missing")
        capabilities = {item.get("type") for item in row.get("capabilities", [])}
        require("devices.capabilities.on_off" in capabilities, "device_on_off_missing")
        resolved[script] = row["id"]
    return resolved


def find_scenario(
    rows: dict[str, dict[str, Any]], payload: dict[str, Any]
) -> str | None:
    """Match one active exact definition or reject a conflict."""
    phrase = normalized(payload["name"])
    matches = [
        (sid, row)
        for sid, row in rows.items()
        if phrase in voice_phrases(row) or normalized(row.get("name", "")) == phrase
    ]
    require(len(matches) <= 1, "scenario_conflict:duplicate_phrase")
    if not matches:
        return None
    sid, row = matches[0]
    exact = all(clean(row.get(key)) == value for key, value in payload.items())
    require(exact and row.get("is_active") is True, "scenario_conflict:definition")
    return sid


def atomic_json(path: Path, value: Any) -> None:
    """Persist a receipt before any external write can begin."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Prevent concurrent local provisioning against the same receipt."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as stream:
        path.chmod(0o600)
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            message = "another_provisioner_running"
            raise ProvisionError(message) from error
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def validate_context_binding(
    current: dict[str, Any],
    expected: dict[str, Any],
    *,
    accepted_revision: str | None = None,
) -> None:
    """Pin full exposure state, permitting only a confirmed own CAS revision."""
    for key in ("provider", "exports", "station_revision", "native_transport"):
        require(current.get(key) == expected.get(key), "native_context_changed")
    revision = (
        expected.get("revision") if accepted_revision is None else accepted_revision
    )
    require(
        isinstance(revision, str) and revision and current.get("revision") == revision,
        "native_context_changed",
    )
    if accepted_revision is None:
        require(
            current.get("exposure") == expected.get("exposure"),
            "native_context_changed",
        )


def alias_exposure_pending(binding: dict[str, Any]) -> bool:
    """Require configured inclusion and live native exposure for both aliases."""
    plan = binding.get("exposure", {})
    return binding.get("aliases_exposed") is not True or (
        plan.get("can_append") is True and plan.get("status") != "unchanged"
    )


class Provisioner:
    """Create reviewed voice actions and reconcile durable write receipts."""

    def __init__(
        self, api: Any, journal_path: Path, scope: str, log: Callable[..., None]
    ) -> None:
        """Store the scoped dependencies without contacting external services."""
        self.api = api
        self.path = Path(journal_path)
        self.scope = scope
        self.log = log
        self.journal = None
        self.binding = None
        self.context_check: Callable[[], Awaitable[dict[str, Any]]] | None = None

    async def revalidate_binding(self) -> None:
        """Refuse writes or success after installation/session transport drift."""
        context_check = self.context_check
        require(context_check is not None, "context_validator_required")
        current = await context_check()
        require(isinstance(current, dict), "ha_control_context_failed")
        require(isinstance(self.binding, dict), "native_context_required")
        validate_context_binding(current, self.binding)
        require(not alias_exposure_pending(current), "alias_exposure_incomplete")

    def load_journal(self) -> None:
        """Read an existing receipt and enforce its account scope."""
        if self.path.exists():
            journal = json.loads(self.path.read_text())
            require(journal.get("version") == 1, "journal_version")
            require(journal.get("scope") == self.scope, "journal_scope_changed")
            self.journal = journal

    def save(self) -> None:
        """Atomically save the current durable receipt."""
        atomic_json(self.path, self.journal)

    def preserve(self, rows: dict[str, dict[str, Any]]) -> None:
        """Verify that every protected scenario remains unchanged."""
        if not self.journal:
            return
        for sid, expected in self.journal["preexisting"].items():
            require(
                sid in rows and digest(semantic(rows[sid])) == expected,
                "preexisting_scenario_changed",
            )

    def operation(self, phrase: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Read an operation after checking its intended target identity."""
        operation = self.journal["operations"].get(phrase)
        if operation:
            require(
                operation["payload_sha256"] == digest(payload),
                "target_identity_changed",
            )
        return operation

    def reconcile_plan(
        self, plans: dict[str, dict[str, Any]], rows: dict[str, dict[str, Any]]
    ) -> dict[str, str | None]:
        """Resolve all desired scenarios against a fresh readback."""
        matches = {}
        for phrase, payload in plans.items():
            sid = find_scenario(rows, payload)
            operation = self.operation(phrase, payload) if self.journal else None
            if operation and not sid and operation["status"] != "rejected":
                label = (
                    "write_pending"
                    if operation["status"] == "pending"
                    else "created_scenario_missing"
                )
                raise ProvisionError(label)
            if operation and operation.get("scenario_id"):
                require(
                    operation["scenario_id"] == sid, "created_scenario_identity_changed"
                )
            matches[phrase] = sid
        return matches

    async def create_one(
        self, phrase: str, payload: dict[str, Any], plans: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Prepare natively, then journal only at the verified POST boundary."""
        await self.revalidate_binding()
        dispatch_started = False

        async def before_dispatch() -> None:
            nonlocal dispatch_started
            require(not dispatch_started, "scenario_dispatch_already_attempted")
            await self.prepare_create_dispatch(phrase, plans)
            self.record_create_intent(phrase, payload)
            dispatch_started = True

        try:
            scenario_id = await self.api.create(payload, before_dispatch)
            require(dispatch_started, "scenario_dispatch_guard_missing")
            self.journal["operations"][phrase]["scenario_id"] = scenario_id
            self.save()
        except ScenarioAlreadyPresentError as present:
            return present.rows
        except Exception as error:  # Reconcile only writes that reached dispatch.
            if not dispatch_started:
                if isinstance(error, ProvisionError):
                    raise
                message = "scenario_preparation_failed"
                raise ProvisionError(message) from error
            if isinstance(error, CreateRejectedError):
                self.journal["operations"][phrase].update(
                    status="rejected", http_status=error.http_status
                )
                self.save()
                self.log("scenario_response_rejected", http_status=error.http_status)
            else:
                self.log("scenario_response_uncertain", error_type=type(error).__name__)
        return await self.reconcile_created(phrase, payload)

    async def prepare_create_dispatch(
        self, phrase: str, plans: dict[str, dict[str, Any]]
    ) -> None:
        """Reconcile cloud state before the last HA await and durable POST intent."""
        rows = await self.api.scenarios()
        self.preserve(rows)
        matches = self.reconcile_plan(plans, rows)
        for target, sid in matches.items():
            operation = self.journal["operations"].get(target)
            if sid and (operation is None or operation["status"] == "rejected"):
                self.journal["preexisting"].setdefault(sid, digest(semantic(rows[sid])))
        self.save()
        await self.revalidate_binding()
        if matches[phrase]:
            raise ScenarioAlreadyPresentError(rows)

    async def reconcile_created(
        self, phrase: str, payload: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """Record observed post-write conflicts without replaying or deleting rows."""
        rows = await self.api.scenarios()
        self.preserve(rows)
        try:
            sid = find_scenario(rows, payload)
        except ProvisionError as error:
            self.journal["operations"][phrase].update(
                status="conflict", error=str(error)
            )
            self.save()
            raise
        operation = self.journal["operations"][phrase]
        require(
            sid,
            "scenario_create_rejected"
            if operation["status"] == "rejected"
            else "write_pending",
        )
        require(
            not operation.get("scenario_id") or operation["scenario_id"] == sid,
            "created_scenario_identity_changed",
        )
        self.confirm(phrase, sid)
        return rows

    def record_create_intent(self, phrase: str, payload: dict[str, Any]) -> None:
        """Fsync the exact intent immediately before the sole transport attempt."""
        self.log("scenario_create_intent", phrase=phrase)
        self.journal["operations"][phrase] = {
            "status": "pending",
            "payload_sha256": digest(payload),
            "payload": payload,
        }
        self.save()

    def confirm(self, phrase: str, sid: str) -> None:
        """Record successful readback for a previously attempted creation."""
        operation = self.journal["operations"].get(phrase)
        if operation:
            operation.update(status="confirmed", scenario_id=sid)
            self.save()

    async def run(self, *, apply: bool = False) -> dict[str, Any]:
        """Plan or apply the workflow after validating current identities."""
        with exclusive_lock(self.path.with_suffix(".lock")):
            self.load_journal()
            devices = resolve_devices(await self.api.devices(), self.binding)
            plans = {
                phrase: scenario_payload(phrase, devices[entity])
                for entity, phrase in TARGETS
            }
            rows = await self.api.scenarios()
            self.preserve(rows)
            matches = self.reconcile_plan(plans, rows)
            await self.revalidate_binding()
            if not apply:
                return {
                    "status": "planned",
                    "planned": [
                        {
                            "phrase": phrase,
                            "existing_id": matches[phrase],
                            "payload": payload,
                        }
                        for phrase, payload in plans.items()
                    ],
                }
            return await self.apply(plans, rows, matches)

    async def apply(
        self,
        plans: dict[str, dict[str, Any]],
        rows: dict[str, dict[str, Any]],
        matches: dict[str, str | None],
    ) -> dict[str, Any]:
        """Create missing targets while reconciling each subsequent readback."""
        if self.journal is None:
            self.journal = {
                "version": 1,
                "scope": self.scope,
                "preexisting": {
                    sid: digest(semantic(row)) for sid, row in rows.items()
                },
                "operations": {},
            }
            self.save()
        for phrase, payload in plans.items():
            # Every readback can include owner changes to the remaining target.
            # Reconcile all targets again before making another create request.
            self.preserve(rows)
            matches = self.reconcile_plan(plans, rows)
            if matches[phrase]:
                sid = matches[phrase]
                if phrase not in self.journal["operations"]:
                    self.journal["preexisting"].setdefault(
                        sid, digest(semantic(rows[sid]))
                    )
                    self.save()
                self.confirm(phrase, sid)
            else:
                rows = await self.create_one(phrase, payload, plans)
        rows = await self.api.scenarios()
        self.preserve(rows)
        final = self.reconcile_plan(plans, rows)
        require(all(final.values()), "scenario_readback_incomplete")
        for phrase, sid in final.items():
            self.confirm(phrase, sid)
        await self.revalidate_binding()
        return {
            "status": "complete",
            "scenarios": final,
            "preserved_scenarios": len(self.journal["preexisting"]),
            "device_control_calls": 0,
            "scenario_execute_calls": 0,
        }


class NativeYandexAPI:
    """Use the installed Yandex session without replaying writes."""

    def __init__(self, session: Any, log: Callable[..., None]) -> None:
        """Store the scoped dependencies without contacting external services."""
        self.session = session
        self.log = log

    async def get(self, path: str) -> dict[str, Any]:
        """Read and validate one native Yandex response."""
        response = await self.session.get(BASE + path, retry=0, timeout=15)
        body = await response.json()
        require(
            response.status == HTTPStatus.OK and body.get("status") == "ok",
            "yandex_read_failed",
        )
        return body

    async def devices(self) -> list[dict[str, Any]]:
        """Read the devices exposed to the active Yandex account."""
        body = await self.get("/m/v3/user/devices")
        require(isinstance(body.get("households"), list), "yandex_devices_shape")
        return [
            device
            for household in body["households"]
            for device in household.get("all", [])
        ]

    async def scenarios(self) -> dict[str, dict[str, Any]]:
        """Read complete scenario definitions including activation state."""
        listing = await self.get("/m/user/scenarios")
        rows = {}
        for row in listing["scenarios"]:
            sid = row["id"]
            body = await self.get("/m/v4/user/scenarios/" + sid + "/edit")
            scenario = body["scenario"]
            scenario.setdefault("is_active", row.get("is_active"))
            require(
                isinstance(scenario.get("is_active"), bool),
                "scenario_activation_unknown",
            )
            rows[sid] = scenario
        self.log("scenarios_read", count=len(rows))
        return rows

    async def create(
        self, payload: dict[str, Any], before_dispatch: Callable[[], Awaitable[None]]
    ) -> str:
        """Submit one creation through the native guarded transport boundary."""
        response = await self.session.request(
            "post",
            CREATE_URL,
            retry=0,
            timeout=20,
            json=payload,
            before_dispatch=before_dispatch,
        )
        if response.status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            response.release()
            raise CreateRejectedError(response.status)
        body = await response.json()
        require(
            response.status in (HTTPStatus.OK, HTTPStatus.CREATED)
            and body.get("status") == "ok",
            "yandex_create_response",
        )
        sid = body.get("scenario_id")
        require(isinstance(sid, str) and sid, "yandex_create_identity_missing")
        return sid


def read_entries(config_root: Path) -> list[dict[str, Any]]:
    """Read native HA entries without modifying storage."""
    path = config_root / ".storage/core.config_entries"
    return json.loads(path.read_text())["data"]["entries"]


def choose_entry(
    entries: list[dict[str, Any]], domain: str, entry_id: str | None = None
) -> dict[str, Any]:
    """Require one active integration entry with the requested identity."""
    matches = [
        row
        for row in entries
        if row.get("domain") == domain
        and row.get("disabled_by") is None
        and (entry_id is None or row.get("entry_id") == entry_id)
    ]
    require(len(matches) == 1, domain + "_entry_identity_ambiguous")
    return matches[0]


class HAExposure:
    """Use the admin-only live-entry compare-and-set service."""

    def __init__(
        self,
        session: Any,
        token: str,
        entry_id: str,
        station_entry_id: str,
        log: Callable[..., None],
    ) -> None:
        """Keep the loopback credentials private and bind both native entries."""
        self.session = session
        self.token = token
        self.entry_id = entry_id
        self.station_entry_id = station_entry_id
        self.log = log
        self.binding = None

    async def request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Call only authenticated loopback admin services without redirects."""
        async with self.session.request(
            method,
            "http://127.0.0.1:8123" + path,
            headers={"Authorization": "Bearer " + self.token},
            json=payload,
            timeout=20,
            allow_redirects=False,
        ) as response:
            require(response.status == HTTPStatus.OK, "ha_control_http_error")
            body = await response.json()
        result = body.get("service_response")
        require(isinstance(result, dict), "ha_control_response_missing")
        require(result.get("ok") is True, result.get("error", "ha_control_failed"))
        return result

    def entry_ids(self) -> dict[str, str]:
        """Identify the two selected integrations without transmitting credentials."""
        return {
            "smart_home_entry_id": self.entry_id,
            "station_entry_id": self.station_entry_id,
        }

    async def context(self, *, accepted_revision: str | None = None) -> dict[str, Any]:
        """Read live context without accepting an unrequested exposure change."""
        result = await self.request(
            "POST",
            "/api/services/kodi_media_control/context?return_response",
            self.entry_ids(),
        )
        require(result.get("ok") is True, "ha_control_context_failed")
        if self.binding is not None:
            validate_context_binding(
                result, self.binding, accepted_revision=accepted_revision
            )
        self.binding = result
        return result

    async def run(self, *, apply: bool = False) -> dict[str, Any]:
        """Append only the fixed aliases when the exact current revision matches."""
        before = await self.context()
        plan = before["exposure"]
        require(
            plan.get("can_append") is True, plan.get("reason", "exposure_unsupported")
        )
        if not apply or plan["status"] == "unchanged":
            return {key: value for key, value in plan.items() if key != "can_append"}
        result = await self.request(
            "POST",
            "/api/services/kodi_media_control/expose?return_response",
            {**self.entry_ids(), "expected_revision": before["revision"]},
        )
        require(
            result.get("ok") is True
            and isinstance(result.get("revision"), str)
            and result["revision"],
            "exposure_write_unconfirmed",
        )
        after = await self.context(accepted_revision=result["revision"])
        require(after["revision"] == result["revision"], "exposure_readback_changed")
        require(
            after["exposure"]["status"] == "unchanged", "exposure_readback_incomplete"
        )
        self.log("exposure_verified", added_entities=result.get("added_entities", 0))
        return result


async def ensure_exposure(
    api: Any,
    exposure: HAExposure,
    log: Callable[..., None],
    *,
    apply: bool,
    polling: tuple[int, float] = (7, 5),
) -> dict[str, Any]:
    """Leave every existing filter untouched when both devices are discoverable."""
    attempts, delay = polling
    binding = await exposure.context()

    async def discovered() -> bool:
        """Distinguish pending discovery from ambiguous device identities."""
        try:
            resolve_devices(await api.devices(), binding)
        except ProvisionError as error:
            if not str(error).startswith("device_not_exported:"):
                raise
            return False
        else:
            return True

    if await discovered() and not alias_exposure_pending(binding):
        return {"status": "already_discovered"}
    result = await exposure.run(apply=apply)
    if not apply:
        return result
    for attempt in range(attempts):
        binding = await exposure.context()
        if not alias_exposure_pending(binding) and await discovered():
            return result
        log("waiting_for_device_discovery", attempt=attempt + 1)
        if attempt + 1 < attempts:
            await asyncio.sleep(delay)
    message = "device_discovery_pending"
    raise ProvisionError(message)


class Progress:
    """Write credential-free progress to the terminal and a private log."""

    def __init__(self) -> None:
        """Store the scoped dependencies without contacting external services."""
        self.directory = Path(tempfile.mkdtemp(prefix="ha-kodi-alice-"))
        self.path = self.directory / "run.jsonl"

    def __call__(self, stage: str, **details: Any) -> None:
        """Write one safe progress record to the private log and terminal."""
        row = {"at": datetime.now(UTC).isoformat(), "stage": stage, **details}
        text = json.dumps(row, ensure_ascii=False)
        with self.path.open("a") as stream:
            stream.write(text + "\n")
        sys.stderr.write(text + "\n")
        sys.stderr.flush()


def arguments() -> argparse.Namespace:
    """Parse explicit provisioning and exposure options."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-root", type=Path, default=Path("/config"))
    parser.add_argument("--station-entry")
    parser.add_argument("--smart-home-entry")
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--expose",
        action="store_true",
        help="Append installation-scoped aliases through the admin atomic service",
    )
    parser.add_argument(
        "--ha-token-stdin",
        action="store_true",
        help="Read the HA admin token from stdin for binding and optional exposure",
    )
    return parser.parse_args()


async def _dispatch_create_request(
    request: Callable[..., Awaitable[Any]],
    method: str,
    url: str,
    kwargs: dict[str, Any],
    before_dispatch: Callable[[], Awaitable[None]],
) -> Any:
    """Revalidate and journal after native preparation, then delegate without a gap."""
    await before_dispatch()
    response = await request(method, url, **kwargs)
    if response.status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        response.release()
        raise CreateRejectedError(response.status)
    return response


def guard_native_session_class(native_class: Any) -> Any:
    """Keep the native prelude and transport while guarding the exact creation POST."""

    class GuardedNativeSession(native_class):
        """Apply the callback only when native preparation reaches transport."""

        def _request(self, method: str, url: str, **kwargs: Any) -> Awaitable[Any]:
            before_dispatch = kwargs.pop("before_dispatch", None)
            request = super()._request
            if method == "post" and url == CREATE_URL:
                require(callable(before_dispatch), "scenario_dispatch_guard_required")
                return _dispatch_create_request(
                    request, method, url, kwargs, before_dispatch
                )
            require(before_dispatch is None, "unexpected_guarded_request")
            return request(method, url, **kwargs)

    return GuardedNativeSession


def native_session_class(config_root: Path) -> Any:
    """Load the installed native Yandex session implementation."""
    source = config_root / "custom_components/yandex_station/core/yandex_session.py"
    require(
        hashlib.sha256(source.read_bytes()).hexdigest() in NATIVE_SESSION_SHA256,
        "native_session_source_changed",
    )
    spec = importlib.util.spec_from_file_location("native_yandex_session", source)
    require(
        spec is not None and spec.loader is not None,
        "native_session_loader_unavailable",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return guard_native_session_class(module.YandexSession)


def configure_native_transport(native: Any, transport: dict[str, Any]) -> None:
    """Preserve the exact native domain, proxy and SSL settings before any request."""
    require(set(transport) == {"domain", "proxy", "ssl"}, "native_transport_incomplete")
    for key, value in transport.items():
        setattr(native, key, value)


def native_entry_revision(entry: dict[str, Any]) -> str:
    """Compare the private stored session to the current in-memory HA entry."""
    return digest(
        {
            "entry_id": entry["entry_id"],
            "domain": entry["domain"],
            "data": entry.get("data", {}),
            "options": entry.get("options", {}),
        }
    )


def ha_control(
    args: argparse.Namespace,
    entries: list[dict[str, Any]],
    station: dict[str, Any],
    session: Any,
    log: Callable[..., None],
) -> HAExposure:
    """Select the native Smart Home entry and require existing admin authentication."""
    target = choose_entry(entries, "yandex_smart_home", args.smart_home_entry)
    token = (
        sys.stdin.read().strip()
        if args.ha_token_stdin
        else os.environ.get("HA_TOKEN", "")
    )
    require(token, "ha_admin_token_required_for_context")
    return HAExposure(session, token, target["entry_id"], station["entry_id"], log)


async def workflow(
    args: argparse.Namespace, log: Callable[..., None]
) -> dict[str, Any]:
    """Use live server binding and the existing configured native session."""
    aiohttp = importlib.import_module("aiohttp")
    entries = read_entries(args.config_root)
    entry = choose_entry(entries, "yandex_station", args.station_entry)
    journal = args.journal or args.config_root / "backups/kodi-media-alice/receipt.json"
    with exclusive_lock(journal.with_suffix(".workflow.lock")):
        async with aiohttp.ClientSession() as session:
            exposure = ha_control(args, entries, entry, session, log)
            binding = await exposure.context()
            require(
                native_entry_revision(entry) == binding["station_revision"],
                "native_session_snapshot_stale",
            )
            scope = (
                str(args.config_root.resolve())
                + ":"
                + entry["entry_id"]
                + ":"
                + digest(binding["provider"])
            )
            runner = Provisioner(None, journal, scope, log)
            runner.binding = binding
            runner.context_check = exposure.context
            runner.load_journal()
            native = native_session_class(args.config_root)(session, **entry["data"])
            configure_native_transport(native, binding["native_transport"])
            require(await native.refresh_cookies(), "native_cookie_refresh_failed")
            runner.api = NativeYandexAPI(native, log)
            if args.expose:
                result = await ensure_exposure(
                    runner.api, exposure, log, apply=args.apply
                )
                log("exposure_result", status=result["status"])
                if not args.apply and result["status"] != "already_discovered":
                    return {"status": "exposure_planned", "exposure": result}
            runner.binding = await exposure.context()
            return await runner.run(apply=args.apply)


def main() -> int:
    """Run the CLI and report only sanitized failure information."""
    os.umask(0o077)
    args = arguments()
    log = Progress()
    log("start", apply=args.apply, exposure=args.expose)
    try:
        result = asyncio.run(workflow(args, log))
    except Exception as error:  # noqa: BLE001 - Never expose native credential-bearing errors.
        label = (
            str(error) if isinstance(error, ProvisionError) else type(error).__name__
        )
        log("incomplete", error=label, log_path=str(log.path))
        return 1
    result["log_path"] = str(log.path)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
