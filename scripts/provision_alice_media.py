# Copyright (c) 2026 Alex Mextner
"""
Plan or reconcile Alice remote scenarios using the installed Yandex.Station session.

Run inside the Home Assistant container. Credentials remain in the existing
integration and are read only; this tool never executes scenarios or device actions.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import fcntl
import hashlib
import importlib.util
import json
import logging
import os
import re
import stat
import sys
import tempfile
import time
import unicodedata
import uuid
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

    from aiohttp import ClientResponse

JsonObject = dict[str, Any]
MAX_PHRASES = 4


class YandexSessionProtocol(Protocol):
    """Methods used from the dynamically imported native Yandex session."""

    async def get(self, url: str, **kwargs: object) -> ClientResponse:
        """Read an authenticated URL."""
        ...

    async def request(self, method: str, url: str, **kwargs: object) -> ClientResponse:
        """Send a request with explicit retry policy."""
        ...

    async def refresh_cookies(self) -> bool:
        """Refresh expired cookies with the already configured account token."""
        ...


API = "https://iot.quasar.yandex.ru"
MARKER = re.compile(r"ничего не делай::,,\.\.::[.,:]{8}")
COMMANDS = {
    "up",
    "down",
    "left",
    "right",
    "ok",
    "back",
    "home",
    "menu",
    "exit",
    "info",
    "play",
    "pause",
    "play_pause",
    "stop",
    "next",
    "previous",
    "volume_up",
    "volume_down",
    "mute",
    "unmute",
    "turn_on",
    "turn_off",
    "seek_forward",
    "seek_backward",
}
DEFAULT_SETTINGS = {
    "continue_execution_after_error": False,
    "is_rollbackable": False,
    "force_rollback": False,
}


class ConflictError(RuntimeError):
    """Current user configuration does not satisfy a safe ownership precondition."""


class UncertainWriteError(RuntimeError):
    """A previous request may have committed; never repeat it without reconciliation."""


class RejectedWriteError(ConflictError):
    """A validated authorization or rate-limit response rejected the mutation."""

    def __init__(
        self,
        status: int,
        retry_not_before: float = 0.0,
        *,
        provider_code: str | None = None,
    ) -> None:
        """Keep safe HTTP/provider rejection evidence and the retry deadline."""
        self.status = status
        self.retry_not_before = retry_not_before
        self.provider_code = provider_code
        super().__init__("cloud_request_rejected_" + (provider_code or str(status)))


def retry_after_deadline(raw: str | None) -> float:
    """Interpret a provider Retry-After value without making another request."""
    if not raw:
        return 0.0
    try:
        return time.time() + max(0, int(raw))
    except ValueError:
        try:
            return max(time.time(), parsedate_to_datetime(raw).timestamp())
        except (ValueError, TypeError, OverflowError):
            return 0.0


def check_retry_after(journal: JsonObject) -> None:
    """Respect a previously recorded rate-limit deadline before cloud reads."""
    if journal.get("retry_not_before", 0.0) > time.time():
        message = "provider_retry_after_still_active"
        raise ConflictError(message)


def record_success(journal: JsonObject, change: JsonObject, scenario_id: str) -> None:
    """Remember confirmed primary and legacy identities for subsequent runs."""
    if change["legacy"]:
        journal.setdefault("legacy", {})[scenario_id] = {
            "name": change["payload"]["name"],
            "marker": change["marker"],
        }
    else:
        journal["owned"][change["marker"]] = scenario_id


def recorded_alias_ids(
    journal: JsonObject,
    by_id: dict[str, JsonObject],
) -> set[str]:
    """Recognize only saved aliases whose exact identity and marker still match."""
    result = set()
    for scenario_id, record in journal.get("legacy", {}).items():
        scenario = by_id.get(scenario_id)
        if (
            scenario is None
            or scenario["name"] != record["name"]
            or action_marker(scenario) != record["marker"]
        ):
            message = "recorded_legacy_alias_missing_or_changed"
            raise ConflictError(message)
        result.add(scenario_id)
    return result


def digest(value: object) -> str:
    """Hash a stable JSON representation for before/after comparison."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def phrase_key(value: str) -> str:
    """Normalize spoken text for punctuation-insensitive collision checks."""
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")  # noqa: RUF001 -- Russian speech normalization
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def voice_phrases(scenario: JsonObject) -> list[str]:
    """Read voice triggers from either native list or edit response shape."""
    result = []
    for item in scenario.get("triggers", []):
        trigger = item.get("trigger", item)
        if trigger.get("type") == "scenario.trigger.voice":
            result.append(trigger["value"])
    return result


def validate_manifest_route(
    marker: str, row: JsonObject
) -> tuple[str, tuple[str, str]]:
    """Validate one command's namespace, route and human-readable name."""
    if not MARKER.fullmatch(marker) or not isinstance(row, dict):
        message = "invalid_marker"
        raise ConflictError(message)
    if (
        row.get("target") not in {"tv", "projector"}
        or row.get("command") not in COMMANDS
    ):
        message = "invalid_target_or_command"
        raise ConflictError(message)
    name = row.get("name")
    if not isinstance(name, str) or not name.startswith("Пульт "):
        message = "duplicate_or_invalid_route_name"
        raise ConflictError(message)
    return name, (row["target"], row["command"])


def collect_manifest_phrases(row: JsonObject, seen: set[str]) -> None:
    """Reject invalid aliases and collisions across the complete manifest."""
    values = row.get("phrases")
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_PHRASES:
        message = "invalid_phrase_count"
        raise ConflictError(message)
    for phrase in values:
        if not isinstance(phrase, str):
            message = "duplicate_or_invalid_phrase"
            raise ConflictError(message)
        key = phrase_key(phrase)
        if not key or key in seen:
            message = "duplicate_or_invalid_phrase"
            raise ConflictError(message)
        seen.add(key)


def load_manifest(path: Path) -> dict[str, JsonObject]:
    """Validate the fixed command manifest before any account operation."""
    manifest = json.loads(path.read_text())
    if not isinstance(manifest, dict) or not manifest:
        message = "manifest_must_be_nonempty_mapping"
        raise ConflictError(message)
    names, routes, phrases = set(), set(), set()
    for marker, row in manifest.items():
        name, route = validate_manifest_route(marker, row)
        if name in names or route in routes:
            message = "duplicate_or_invalid_route_name"
            raise ConflictError(message)
        collect_manifest_phrases(row, phrases)
        names.add(name)
        routes.add(route)
    return manifest


def build_payload(marker: str, row: JsonObject) -> JsonObject:
    """Build one scenario that only forwards the exact marker to its requester."""
    return {
        "name": row["name"],
        "icon": "tv",
        "triggers": [
            {"trigger": {"type": "scenario.trigger.voice", "value": phrase}}
            for phrase in row["phrases"]
        ],
        "steps": [
            {
                "type": "scenarios.steps.actions.v2",
                "parameters": {
                    "items": [
                        {
                            "id": "requested-device",
                            "type": "step.action.item.requested_device_with_assistant",
                            "value": {
                                "type": "devices.capabilities.quasar.server_action",
                                "state": {"instance": "text_action", "value": marker},
                            },
                        }
                    ]
                },
            }
        ],
        "settings": copy.deepcopy(DEFAULT_SETTINGS),
    }


def action_marker(scenario: JsonObject) -> str | None:
    """Return a marker only for a single unambiguous requested-device action."""
    try:
        steps = scenario["steps"]
        if len(steps) != 1 or steps[0]["type"] != "scenarios.steps.actions.v2":
            return None
        parameters = steps[0]["parameters"]
        if set(parameters) != {"items"} or len(parameters["items"]) != 1:
            return None
        item = parameters["items"][0]
        value = item["value"]
        state = value["state"]
        if (
            item["id"] != "requested-device"
            or item["type"] != "step.action.item.requested_device_with_assistant"
            or value["type"] != "devices.capabilities.quasar.server_action"
            or set(state) != {"instance", "value"}
            or state["instance"] != "text_action"
        ):
            return None
        return state["value"]
    except (KeyError, TypeError, IndexError):
        return None


def canonical_fields(value: JsonObject, keys: tuple[str, ...]) -> JsonObject:
    """Normalize the selected semantic fields of a cloud wrapper."""
    result = {}
    for key in keys:
        if key in value:
            result[key] = canonical(value[key])
    return result


def canonical_mapping(value: JsonObject) -> JsonObject:
    """Normalize mapping members while excluding cloud display annotations."""
    ignored = {
        "locality",
        "locality_status",
        "icon_url",
        "created_by",
        "household_ids",
        "archived",
        "slot_options",
    }
    return {key: canonical(item) for key, item in value.items() if key not in ignored}


def canonical(value: object) -> object:
    """Remove cloud presentation annotations, retaining all execution semantics."""
    if isinstance(value, list):
        return [canonical(item) for item in value]
    if not isinstance(value, dict):
        return value
    if str(value.get("type", "")).startswith("devices.capabilities."):
        return canonical_fields(value, ("type", "state"))
    if "trigger" in value:
        return canonical_fields(value, ("trigger", "filters"))
    return canonical_mapping(value)


def payload_from(scenario: JsonObject) -> JsonObject:
    """Extract writable scenario fields while preserving user settings."""
    result = {
        key: copy.deepcopy(scenario[key])
        for key in ("name", "icon", "steps", "effective_time", "settings")
        if key in scenario
    }
    result["triggers"] = []
    for wrapper in scenario.get("triggers", []):
        trigger = wrapper.get("trigger", wrapper)
        item = {
            "trigger": {key: copy.deepcopy(trigger[key]) for key in ("type", "value")}
        }
        if "filters" in wrapper:
            item["filters"] = copy.deepcopy(wrapper["filters"])
        result["triggers"].append(item)
    return result


def matches(scenario: JsonObject, payload: JsonObject) -> bool:
    """Require enabled state and the same functional scenario definition."""
    return scenario.get("is_active") is True and canonical(
        payload_from(scenario)
    ) == canonical(payload)


def bind_account(journal: JsonObject, account: JsonObject) -> None:
    """Bind ownership to the verified UID and refresh replaceable entry metadata."""
    previous = journal.get("account")
    if previous is not None and (
        not isinstance(previous, dict) or previous.get("uid") != account["uid"]
    ):
        msg = "journal_belongs_to_different_yandex_account"
        raise ConflictError(msg)
    journal["account"] = copy.deepcopy(account)
    journal.setdefault("owned", {})
    journal.setdefault("pending", {})
    journal.setdefault("legacy", {})


def repair_payload(
    scenario: JsonObject, repair: JsonObject, marker: str, command: JsonObject
) -> JsonObject:
    """Replace only an explicitly approved legacy action with its new marker."""
    if scenario.get("name") != repair["name"] or scenario.get("is_active") is not True:
        msg = "legacy_name_or_enabled_state_changed"
        raise ConflictError(msg)
    desired = payload_from(scenario)
    if action_marker(scenario) == marker:
        return desired
    try:
        steps = scenario["steps"]
        items = steps[0]["parameters"]["items"]
        item = items[0]
        value = item["value"]
        correct = (
            len(steps) == 1
            and steps[0]["type"] == "scenarios.steps.actions.v2"
            and len(items) == 1
            and item["type"] == "step.action.item.device"
            and item["id"] == repair["previous_item_id"]
            and value["id"] == repair["previous_item_id"]
            and len(value["capabilities"]) == 1
            and canonical(value["capabilities"][0]) == repair["previous_capability"]
            and not value.get("directives")
        )
    except (KeyError, TypeError, IndexError):
        correct = False
    if not correct:
        msg = "legacy_action_precondition_changed"
        raise ConflictError(msg)
    desired["steps"] = build_payload(marker, command)["steps"]
    return desired


def scenario_candidates(
    marker: str,
    name: str,
    snapshot: list[JsonObject],
    repair_ids: set[str],
) -> list[JsonObject]:
    """Find primary scenarios by the reserved name or exact action marker."""
    result = []
    for scenario in snapshot:
        if scenario["id"] in repair_ids:
            continue
        if scenario["name"] == name or action_marker(scenario) == marker:
            result.append(scenario)
    return result


def validate_scenario_candidate(
    marker: str,
    name: str,
    existing: JsonObject | None,
    owned_id: str | None,
) -> None:
    """Require matching ownership, marker and the owner's enabled state."""
    if owned_id and (not existing or existing["id"] != owned_id):
        message = "recorded_managed_scenario_missing_or_replaced"
        raise ConflictError(message)
    if not existing:
        return
    if (
        existing["name"] != name
        or action_marker(existing) != marker
        or existing.get("is_active") is not True
    ):
        message = "managed_name_marker_or_enabled_state_conflict"
        raise ConflictError(message)


def check_phrase_collisions(
    phrases: list[str],
    snapshot: list[JsonObject],
    existing_id: str | None,
) -> None:
    """Reject a desired phrase already owned by any other cloud scenario."""
    keys = {phrase_key(value) for value in phrases}
    for scenario in snapshot:
        if scenario["id"] == existing_id:
            continue
        other = {phrase_key(value) for value in voice_phrases(scenario)}
        if keys.intersection(other):
            message = "voice_phrase_already_owned_by_another_scenario"
            raise ConflictError(message)


def make_change(
    marker: str,
    payload: JsonObject,
    existing: JsonObject | None,
    *,
    legacy: bool = False,
) -> JsonObject:
    """Describe one already validated create, update or unchanged definition."""
    scenario_id = existing["id"] if existing else None
    if existing is None:
        kind = "create"
    elif matches(existing, payload):
        kind = "keep"
    else:
        kind = "update"
    return {
        "key": "legacy:" + scenario_id if legacy else marker,
        "marker": marker,
        "payload": payload,
        "legacy": legacy,
        "id": scenario_id,
        "kind": kind,
        "before": digest(canonical(existing)) if existing else None,
    }


def plan_command(
    marker: str,
    row: JsonObject,
    snapshot: list[JsonObject],
    journal: JsonObject,
    repair_ids: set[str],
) -> JsonObject:
    """Preflight one primary command without writing anything."""
    candidates = scenario_candidates(marker, row["name"], snapshot, repair_ids)
    if len(candidates) > 1:
        message = "duplicate_managed_scenario"
        raise ConflictError(message)
    existing = candidates[0] if candidates else None
    validate_scenario_candidate(
        marker,
        row["name"],
        existing,
        journal.get("owned", {}).get(marker),
    )
    check_phrase_collisions(
        row["phrases"],
        snapshot,
        existing["id"] if existing else None,
    )
    return make_change(marker, build_payload(marker, row), existing)


def plan_legacy(
    repair: JsonObject,
    by_id: dict[str, JsonObject],
    routes: dict[tuple[str, str], tuple[str, JsonObject]],
) -> JsonObject:
    """Validate one explicitly approved legacy scenario before replacing its step."""
    route = (repair["target"], repair["command"])
    if repair["id"] not in by_id or route not in routes:
        message = "legacy_scenario_or_route_missing"
        raise ConflictError(message)
    marker, row = routes[route]
    existing = by_id[repair["id"]]
    payload = repair_payload(existing, repair, marker, row)
    return make_change(marker, payload, existing, legacy=True)


def plan(
    manifest: dict[str, JsonObject],
    snapshot: list[JsonObject],
    journal: JsonObject,
    repairs: list[JsonObject],
) -> list[JsonObject]:
    """Preflight all names, phrases, ownership records and legacy target shapes."""
    by_id = {scenario["id"]: scenario for scenario in snapshot}
    repair_ids = {repair["id"] for repair in repairs}
    if len(by_id) != len(snapshot) or len(repair_ids) != len(repairs):
        message = "duplicate_cloud_or_repair_id"
        raise ConflictError(message)
    repair_ids.update(recorded_alias_ids(journal, by_id))
    routes = {
        (row["target"], row["command"]): (marker, row)
        for marker, row in manifest.items()
    }
    changes = [
        plan_command(marker, row, snapshot, journal, repair_ids)
        for marker, row in manifest.items()
    ]
    changes.extend(plan_legacy(repair, by_id, routes) for repair in repairs)
    return changes


def confirm_pending(
    snapshot: list[JsonObject], journal: JsonObject, save: Callable[[JsonObject], None]
) -> None:
    """Confirm previously sent writes by exact definition without replaying them."""
    for key, pending in list(journal.get("pending", {}).items()):
        candidates = [
            row
            for row in snapshot
            if (
                row["id"] == pending["id"]
                if pending.get("id")
                else row["name"] == pending["payload"]["name"]
                and action_marker(row) == pending["marker"]
            )
        ]
        if len(candidates) != 1 or not matches(candidates[0], pending["payload"]):
            msg = "pending_request_not_reconciled_no_retry"
            raise UncertainWriteError(msg)
        record_success(journal, pending, candidates[0]["id"])
        del journal["pending"][key]
        save(journal)


def require_readback(scenario: JsonObject, payload: JsonObject) -> None:
    """Reject any saved definition that differs from the intended action."""
    if not matches(scenario, payload):
        message = "written_scenario_readback_mismatch"
        raise UncertainWriteError(message)


async def write_change(
    api: NativeClient,
    change: JsonObject,
    journal: JsonObject,
    save: Callable[[JsonObject], None],
    emit: Callable[..., None],
) -> None:
    """Durably record one write and reconcile any uncertain delivery."""
    if change["id"]:
        current = await api.detail(change["id"])
        if digest(canonical(current)) != change["before"]:
            msg = "scenario_changed_since_plan"
            raise ConflictError(msg)
    # Durable intent precedes every write; native retries are disabled.
    journal["pending"][change["key"]] = copy.deepcopy(change)
    save(journal)
    emit(
        "writing",
        name=change["payload"]["name"],
        kind=change["kind"],
        scenario_id=change["id"],
    )
    try:
        if change["kind"] == "create":
            scenario_id = await api.create(change["payload"])
            journal["pending"][change["key"]]["id"] = scenario_id
            save(journal)
        else:
            scenario_id = change["id"]
            await api.update(scenario_id, change["payload"])
        observed = await api.detail(scenario_id)
        require_readback(observed, change["payload"])
        confirm_pending([observed], journal, save)
    except RejectedWriteError as error:
        del journal["pending"][change["key"]]
        journal["retry_not_before"] = max(
            journal.get("retry_not_before", 0.0),
            error.retry_not_before,
        )
        save(journal)
        emit(
            "write_rejected",
            http_status=error.status,
            provider_code=error.provider_code,
            retry_not_before=journal["retry_not_before"],
            intent_cleared=True,
        )
        raise
    except Exception as error:  # noqa: BLE001 -- keep unknown writes pending
        emit(
            "write_response_unconfirmed",
            error_class=type(error).__name__,
            reason=str(error)
            if type(error) in {ConflictError, UncertainWriteError, RejectedWriteError}
            else "transport_or_readback_failed",
        )
        # A lost response may follow a successful create. Re-read without replay.
        try:
            observed_snapshot = await api.snapshot()
            confirm_pending(observed_snapshot, journal, save)
        except Exception:  # noqa: BLE001 -- never replay an uncertain write
            emit(
                "uncertain_write",
                name=change["payload"]["name"],
                retry_allowed=False,
            )
            msg = "cloud_write_outcome_requires_reconciliation"
            raise UncertainWriteError(msg) from None


def report_changes(
    changes: list[JsonObject],
    manifest: dict[str, JsonObject],
    emit: Callable[..., None],
) -> None:
    """Report the concrete plan using only nonsecret command metadata."""
    for change in changes:
        row = manifest[change["marker"]]
        emit(
            "planned_scenario",
            name=change["payload"]["name"],
            kind=change["kind"],
            scenario_id=change["id"],
            target=row["target"],
            command=row["command"],
        )


async def apply_changes(
    api: NativeClient,
    changes: list[JsonObject],
    journal: JsonObject,
    save: Callable[[JsonObject], None],
    emit: Callable[..., None],
) -> JsonObject:
    """Apply a fully preflighted plan, preserving receipts after every write."""
    totals = {"created": 0, "updated": 0}
    for change in changes:
        if change["kind"] == "keep":
            record_success(journal, change, change["id"])
            continue
        await write_change(api, change, journal, save, emit)
        totals["created" if change["kind"] == "create" else "updated"] += 1
        emit("verified_write", name=change["payload"]["name"])
    save(journal)
    return totals


def verify_preserved(
    before: list[JsonObject],
    after: list[JsonObject],
    changed_ids: set[str],
) -> None:
    """Require every preexisting unrelated definition to remain unchanged."""
    after_ids = {row["id"]: row for row in after}
    for scenario in before:
        if scenario["id"] not in after_ids:
            message = "existing_scenario_disappeared"
            raise ConflictError(message)
        if scenario["id"] in changed_ids:
            continue
        if canonical(after_ids[scenario["id"]]) != canonical(scenario):
            message = "unrelated_scenario_changed"
            raise ConflictError(message)


async def reconcile(  # noqa: PLR0913 -- explicit persistence and audit boundaries
    api: NativeClient,
    manifest: dict[str, JsonObject],
    repairs: list[JsonObject],
    journal: JsonObject,
    save: Callable[[JsonObject], None],
    *,
    emit: Callable[..., None],
    apply: bool = False,
    backup: Callable[[list[JsonObject]], None] | None = None,
) -> JsonObject:
    """Reconcile definitions only. Pending POSTs are never retried speculatively."""
    check_retry_after(journal)
    before = await api.snapshot()
    if journal.get("pending"):
        if not apply:
            message = "pending_request_requires_reconciliation"
            raise UncertainWriteError(message)
        confirm_pending(before, journal, save)
    changes = plan(manifest, before, journal, repairs)
    result = {
        "planned_create": sum(item["kind"] == "create" for item in changes),
        "planned_update": sum(item["kind"] == "update" for item in changes),
        "unchanged": sum(item["kind"] == "keep" for item in changes),
        "created": 0,
        "updated": 0,
        "scenarios_before": len(before),
        "device_control_calls": 0,
        "scenario_execute_calls": 0,
    }
    emit("plan", **result)
    report_changes(changes, manifest, emit)
    if not apply:
        return result
    if backup:
        backup(before)
    result.update(await apply_changes(api, changes, journal, save, emit))
    after = await api.snapshot()
    changed_ids = {change["id"] for change in changes if change["kind"] == "update"}
    verify_preserved(before, after, changed_ids)
    remaining = plan(manifest, after, journal, repairs)
    if any(change["kind"] != "keep" for change in remaining):
        message = "final_readback_does_not_match_manifest"
        raise ConflictError(message)
    result.update(
        scenarios_after=len(after),
        managed_verified=len(manifest),
        legacy_verified=len(repairs),
        unrelated_preserved=len(before) - len(changed_ids),
    )
    emit("verified", **result)
    return result


def sanitized_cloud_message(value: object) -> str | None:
    """Retain provider explanations while removing credential-shaped content."""
    if not isinstance(value, str):
        return None
    text = re.sub(r"(?i)\bbearer\s+\S+", "Bearer [redacted]", value)
    text = re.sub(
        r"(?i)\b(?:authorization|cookie|password|secret|(?:[a-z]+[_-])?token|session[_-]?id)"
        r"\s*[:=]\s*[^\r\n]+",
        "[redacted]",
        text,
    )
    return re.sub(r"\b[A-Za-z0-9_+/=-]{32,}\b", "[redacted]", text)[:1000]


def cloud_response_evidence(status: int, body: object) -> JsonObject:
    """Select only sanitized application error metadata, never raw response data."""
    data = body if isinstance(body, dict) else {}
    code = data.get("code")
    request_id = data.get("request_id")
    return {
        "http_status": status,
        "app_status": data.get("status")
        if data.get("status") in ("ok", "error")
        else None,
        "provider_code": code
        if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,100}", code)
        else None,
        "message": sanitized_cloud_message(data.get("message")),
        "provider_request_id": request_id
        if isinstance(request_id, str)
        and re.fullmatch(
            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", request_id
        )
        else None,
        "body_type": type(body).__name__,
    }


def definite_write_rejection(
    method: str, status: int, body: object, retry_after: str | None
) -> RejectedWriteError | None:
    """Recognize explicit rejection; unknown/duplicate-phrase errors stay uncertain."""
    if method not in {"post", "put"}:
        return None
    if status in {
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.TOO_MANY_REQUESTS,
    }:
        return RejectedWriteError(status, retry_after_deadline(retry_after))
    if (
        status == HTTPStatus.OK
        and isinstance(body, dict)
        and body.get("status") == "error"
        and body.get("code") == "TRIGGERS_LIMIT_REACHED"
    ):
        # The first-party validator rejects structurally impossible >4-phrase payloads.
        return RejectedWriteError(status, provider_code="TRIGGERS_LIMIT_REACHED")
    return None


class NativeClient:
    """Small allowlisted adapter. No device/scenario execution endpoint exists here."""

    def __init__(
        self, session: YandexSessionProtocol, emit: Callable[..., None]
    ) -> None:
        """Use the installed session and a sanitized progress reporter."""
        self.session, self.emit = session, emit

    @staticmethod
    def checked_id(value: str) -> str:
        """Permit only canonical UUID scenario identifiers in API paths."""
        try:
            parsed = str(uuid.UUID(value))
        except (ValueError, TypeError, AttributeError):
            msg = "invalid_cloud_scenario_id"
            raise ConflictError(msg) from None
        if parsed != value.lower():
            msg = "invalid_cloud_scenario_id"
            raise ConflictError(msg)
        return parsed

    async def request(
        self, method: str, route: str, payload: JsonObject | None = None
    ) -> JsonObject:
        """Send one request, explicitly disabling native mutation retries."""
        kwargs = {"timeout": 25}
        if payload is not None:
            kwargs["json"] = payload
        # Even a credential refresh must not replay an uncertain mutation.
        response = await self.session.request(method, API + route, retry=0, **kwargs)
        try:
            result = await response.json()
        except Exception:  # noqa: BLE001 -- malformed/lost response bodies stay uncertain
            result = None
        if (
            response.status == HTTPStatus.OK
            and isinstance(result, dict)
            and result.get("status") == "ok"
        ):
            return result
        # Preserve actionable nonsecret evidence before any exception is raised.
        self.emit(
            "cloud_error_response", **cloud_response_evidence(response.status, result)
        )
        rejection = definite_write_rejection(
            method, response.status, result, response.headers.get("Retry-After")
        )
        if rejection is not None:
            raise rejection
        if response.status != HTTPStatus.OK:
            raise ConflictError("cloud_http_" + str(response.status))
        msg = "cloud_response_not_ok"
        raise ConflictError(msg)

    async def snapshot(self) -> list[JsonObject]:
        """Read every current scenario definition, without launching anything."""
        result = await self.request("get", "/m/user/scenarios")
        rows = result.get("scenarios")
        if not isinstance(rows, list):
            msg = "invalid_scenario_list"
            raise ConflictError(msg)
        result = []
        for index, row in enumerate(rows):
            result.append(await self.detail(row["id"]))
            if (index + 1) % 20 == 0:
                self.emit("read_progress", scenarios=index + 1, total=len(rows))
        return result

    async def detail(self, scenario_id: str) -> JsonObject:
        """Read one definition and require the response to identify that object."""
        scenario_id = self.checked_id(scenario_id)
        data = await self.request(
            "get", "/m/v4/user/scenarios/" + scenario_id + "/edit"
        )
        scenario = data.get("scenario", {})
        if scenario.get("id") != scenario_id:
            msg = "scenario_detail_id_mismatch"
            raise ConflictError(msg)
        return scenario

    async def create(self, payload: JsonObject) -> str:
        """Create a definition once and return its canonical identifier."""
        data = await self.request("post", "/m/v4/user/scenarios", payload)
        return self.checked_id(data.get("scenario_id"))

    async def update(self, scenario_id: str, payload: JsonObject) -> None:
        """Update a definition once, never executing the stored action."""
        await self.request(
            "put", "/m/v4/user/scenarios/" + self.checked_id(scenario_id), payload
        )


def private_file(path: Path) -> None:
    """Refuse state files that are shared, linked or owned by another user."""
    if not path.exists():
        return
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
        or metadata.st_nlink != 1
    ):
        msg = "state_file_not_private_owned_regular_file"
        raise ConflictError(msg)


def atomic_json(path: Path, value: object) -> None:
    """Persist private JSON with file and directory durability."""
    private_file(path)
    fd, temporary = tempfile.mkstemp(prefix=".alice-media-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


async def verify_identity(
    session: YandexSessionProtocol, expected_login: str, expected_uid: str
) -> str:
    """Refresh expired cookies with the configured token, in memory only."""
    for attempt in range(2):
        response = await session.get("https://yandex.ru/iot?storage=1", timeout=25)
        if response.status != HTTPStatus.OK:
            msg = "yandex_identity_http_failure"
            raise ConflictError(msg)
        identity = await response.json()
        user = identity.get("storage", {}).get("user", {})
        uid = str(user.get("uid", ""))
        if uid:
            if uid != expected_uid or user.get("login") != expected_login:
                msg = "authenticated_yandex_identity_mismatch"
                raise ConflictError(msg)
            return uid
        if attempt == 0 and await session.refresh_cookies():
            continue
        msg = "yandex_session_refresh_failed"
        raise ConflictError(msg)
    msg = "yandex_session_identity_unavailable"
    raise ConflictError(msg)


async def reconcile_account(
    args: argparse.Namespace,
    api: NativeClient,
    account: JsonObject,
    emit: Callable[..., None],
) -> JsonObject:
    """Use one authoritative receipt and lock for the authenticated account."""
    receipt = account_receipt_path(args.config, account)
    lock = (
        acquire_account_lock(args.config, account)
        if args.apply or receipt.parent.exists()
        else None
    )
    try:
        journal = {}
        if lock is not None:
            private_file(receipt)
            journal = json.loads(receipt.read_text()) if receipt.exists() else {}
        bind_account(journal, account)
        emit("receipt_selected", path=str(receipt))

        def save(value: JsonObject) -> None:
            atomic_json(receipt, value)

        def backup(snapshot: list[JsonObject]) -> None:
            stamp = (
                time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                + "-"
                + uuid.uuid4().hex[:8]
            )
            path = receipt.parent / ("before-" + stamp + ".json")
            atomic_json(path, {"account": account, "scenarios": snapshot})
            emit("backup_created", path=str(path), scenarios=len(snapshot))

        return await reconcile(
            api,
            load_manifest(args.manifest),
            json.loads(args.legacy_manifest.read_text()) if args.repair_legacy else [],
            journal,
            save,
            emit=emit,
            apply=args.apply,
            backup=backup,
        )
    finally:
        if lock is not None:
            os.close(lock)


async def run(args: argparse.Namespace, emit: Callable[..., None]) -> JsonObject:
    """Bind the native account, load the private receipt and reconcile definitions."""
    from aiohttp import ClientSession  # noqa: PLC0415

    entries = json.loads((args.config / ".storage/core.config_entries").read_text())[
        "data"
    ]["entries"]
    selected = [
        entry
        for entry in entries
        if entry["domain"] == "yandex_station" and entry["entry_id"] == args.entry_id
    ]
    if len(selected) != 1 or selected[0]["title"] != args.expected_login:
        msg = "configured_yandex_station_account_mismatch"
        raise ConflictError(msg)
    entry = selected[0]
    source = args.config / "custom_components/yandex_station/core/yandex_session.py"
    spec = importlib.util.spec_from_file_location(
        "alice_media_native_yandex_session", source
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Third-party errors may contain auth data; log only our fixed error codes.
    logging.getLogger(module.__name__).disabled = True
    async with ClientSession() as http:
        session = module.YandexSession(
            http,
            **{
                key: entry["data"][key]
                for key in ("cookie", "x_token", "music_token")
                if key in entry["data"]
            },
        )
        uid = await verify_identity(session, args.expected_login, args.expected_uid)
        account = {"entry_id": args.entry_id, "login": args.expected_login, "uid": uid}
        emit("account_verified", **account)
        return await reconcile_account(
            args,
            NativeClient(session, emit),
            account,
            emit,
        )


def private_directory(path: Path) -> None:
    """Require a private directory owned by the current operating-system user."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
    ):
        message = "state_directory_not_private_owned_directory"
        raise ConflictError(message)


def account_receipt_path(config: Path, account: JsonObject) -> Path:
    """Select the only receipt path for a verified UID in this HA configuration."""
    identity = digest({"uid": account["uid"]})
    return (
        config.resolve()
        / "backups/alice-media-scenarios"
        / ("account-" + identity)
        / "receipt.json"
    )


def acquire_account_lock(config: Path, account: JsonObject) -> int:
    """Serialize receipt access and cloud writes for one verified account."""
    path = account_receipt_path(config, account).with_name("receipt.lock")
    private_directory(path.parent)
    private_file(path)
    descriptor = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def main() -> int:
    """Run the CLI with private automatic logs and a serialized mutation lock."""
    os.umask(0o077)
    directory = Path(tempfile.mkdtemp(prefix="alice-media-provision-"))
    log_path = directory / "execution.jsonl"
    started = time.monotonic()

    def emit(stage: str, **data: object) -> None:
        line = json.dumps(
            {
                "at": time.strftime("%FT%TZ", time.gmtime()),
                "stage": stage,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                **data,
            },
            ensure_ascii=False,
        )
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
        with log_path.open("a") as stream:
            stream.write(line + "\n")

    emit("start", log=str(log_path))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/config"))
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--legacy-manifest", type=Path)
    parser.add_argument("--entry-id", required=True)
    parser.add_argument("--expected-login", required=True)
    parser.add_argument("--expected-uid", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--repair-legacy", action="store_true")
    status = 1
    try:
        args = parser.parse_args()
        args.manifest = (
            args.manifest or args.config / "packages/alice_media_commands.json"
        )
        args.legacy_manifest = (
            args.legacy_manifest
            or args.config / "scripts/alice_media_legacy_scenarios.json"
        )
        result = asyncio.run(run(args, emit))
        emit(
            "complete",
            mode="apply" if args.apply else "plan",
            log=str(log_path),
            result=result,
        )
        status = 0
    except SystemExit as error:
        status = error.code
    except BaseException as error:  # noqa: BLE001 -- sanitize CLI failures
        # Never serialize exception messages from the HTTP or integration dependencies.
        emit(
            "failed",
            error_class=type(error).__name__,
            reason=str(error)
            if type(error) in {ConflictError, UncertainWriteError, RejectedWriteError}
            else "operation_failed",
            log=str(log_path),
        )
    finally:
        emit("finished", return_code=status, log=str(log_path))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
