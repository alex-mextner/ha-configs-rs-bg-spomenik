"""Synchronous guards for fixed, installation-bound Kodi exports."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

DOMAIN = "kodi_media_control"
# The official Yaha Cloud catalog page links this exact provider skill.
# https://dialogs.yandex.ru/store/skills/cef326b2-home-assistant
YAHA_SKILL_ID = "5c84070f-ccd7-4ed3-9b43-9e6b5e50789c"
TARGETS = (
    ("script.kodi_movie_on_projector", "Фильм на проекторе"),
    ("script.kodi_series_on_projector", "Сериал на проекторе"),
)


class ControlError(RuntimeError):
    """A fixed public error label without configuration contents."""


def require(condition: Any, label: str) -> None:
    """Reject an unsafe precondition without disclosing its values."""
    if not condition:
        raise ControlError(label)


def digest(value: Any) -> str:
    """Hash a stable JSON representation without returning its contents."""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def entry_snapshot(entry: Any) -> dict[str, Any]:
    """Copy the current native entry fields used by the compare-and-set guard."""
    return {
        "entry_id": entry.entry_id,
        "domain": entry.domain,
        "data": copy.deepcopy(dict(entry.data)),
        "options": copy.deepcopy(dict(entry.options)),
    }


def provider_identity(entry: Any) -> dict[str, str]:
    """Read an installation identity from the selected native entry."""
    connection = entry.data.get("connection_type")
    skill = entry.options.get("skill", {})
    if connection in {"cloud", "cloud_plus"}:
        instance = entry.data.get("cloud_instance", {}).get("id")
        require(isinstance(instance, str) and instance, "cloud_identity_missing")
        skill_id = YAHA_SKILL_ID if connection == "cloud" else skill.get("id")
        identity = {"connection_type": connection, "instance_id": instance}
    else:
        require(connection == "direct", "provider_connection_unsupported")
        user = skill.get("user_id")
        require(isinstance(user, str) and user, "direct_identity_missing")
        skill_id = skill.get("id")
        identity = {"connection_type": connection, "user_id": user}
    require(isinstance(skill_id, str) and skill_id, "provider_skill_missing")
    identity["skill_id"] = skill_id
    return identity


def simple_entities(options: Mapping[str, Any]) -> list[str]:
    """Accept only an existing nonempty explicit list for additive changes."""
    require(
        options.get("filter_source", "config_entry") == "config_entry",
        "exposure_source_requires_review",
    )
    current = options.get("filter", {})
    require(
        isinstance(current, Mapping) and set(current) <= {"include_entities"},
        "complex_exposure_filter_requires_review",
    )
    selected = current.get("include_entities", [])
    require(
        isinstance(selected, list) and all(isinstance(row, str) for row in selected),
        "exposure_filter_shape",
    )
    require(selected, "unrestricted_exposure_requires_review")
    return list(selected)


def exposure_plan(
    options: Mapping[str, Any], exports: list[dict[str, str]]
) -> dict[str, Any]:
    """Describe an additive plan without exposing unrelated option values."""
    try:
        selected = simple_entities(options)
    except ControlError as error:
        return {"can_append": False, "status": "blocked", "reason": str(error)}
    missing = {row["entity_id"] for row in exports} - set(selected)
    return {
        "can_append": True,
        "status": "planned" if missing else "unchanged",
        "preserved_entities": len(selected),
        "added_entities": len(missing),
    }


class ExposureControl:
    """Compare and update live entries synchronously in HA's event loop."""

    def __init__(
        self,
        get_entry: Callable[[str], Any],
        update_entry: Callable[..., Any],
        get_state: Callable[[str], Any],
        native_transport: Mapping[str, Any],
        smart_home_entry_id: str,
    ) -> None:
        """Keep only the callbacks and transport configured at HA setup."""
        self.get_entry = get_entry
        self.update_entry = update_entry
        self.get_state = get_state
        self.transport = {
            key: native_transport.get(key) for key in ("domain", "proxy", "ssl")
        }
        self.smart_home_entry_id = smart_home_entry_id
        self.is_exposed: Callable[[Any, str], bool] | None = None

    def entry(self, entry_id: str, domain: str) -> Any:
        """Reject disabled entries and mismatched integration domains."""
        entry = self.get_entry(entry_id)
        require(
            entry is not None and entry.domain == domain and entry.disabled_by is None,
            "native_entry_unavailable",
        )
        return entry

    def binding(self, smart_home_entry_id: str) -> dict[str, Any]:
        """Derive two fixed alias IDs from the actual local installation."""
        require(
            smart_home_entry_id == self.smart_home_entry_id,
            "smart_home_entry_scope_mismatch",
        )
        entry = self.entry(smart_home_entry_id, "yandex_smart_home")
        provider = provider_identity(entry)
        installation = digest(provider)
        return {
            "provider": provider,
            "exports": [
                {
                    "script_id": script,
                    "entity_id": "button."
                    + script.removeprefix("script.")
                    + "_"
                    + installation[:32],
                    "name": name,
                    "installation": installation,
                }
                for script, name in TARGETS
            ],
        }

    def context(
        self, smart_home_entry_id: str, station_entry_id: str
    ) -> dict[str, Any]:
        """Return admin-only binding and transport, never native credentials."""
        smart = self.entry(smart_home_entry_id, "yandex_smart_home")
        station = self.entry(station_entry_id, "yandex_station")
        binding = self.binding(smart_home_entry_id)
        for row in binding["exports"]:
            state = self.get_state(row["entity_id"])
            require(
                state is not None
                and state.attributes.get("kodi_media_script") == row["script_id"]
                and state.attributes.get("kodi_media_installation")
                == row["installation"],
                "alias_not_ready",
            )
        revision = digest(
            {
                "smart_home": entry_snapshot(smart),
                "station": entry_snapshot(station),
                "native_transport": self.transport,
            }
        )
        return {
            "ok": True,
            "revision": revision,
            "station_revision": digest(entry_snapshot(station)),
            "smart_home_entry_id": smart_home_entry_id,
            "station_entry_id": station_entry_id,
            "native_transport": copy.deepcopy(self.transport),
            "exposure": exposure_plan(smart.options, binding["exports"]),
            "aliases_exposed": self.is_exposed is not None
            and all(
                self.is_exposed(smart, row["entity_id"]) is True
                for row in binding["exports"]
            ),
            **binding,
        }

    def expose(
        self,
        smart_home_entry_id: str,
        station_entry_id: str,
        expected_revision: str,
    ) -> dict[str, Any]:
        """Append only the two fixed aliases with no await between check and write."""
        current = self.context(smart_home_entry_id, station_entry_id)
        require(current["revision"] == expected_revision, "exposure_revision_conflict")
        entry = self.entry(smart_home_entry_id, "yandex_smart_home")
        selected = simple_entities(entry.options)
        wanted = list(selected)
        for row in current["exports"]:
            if row["entity_id"] not in wanted:
                wanted.append(row["entity_id"])
        if wanted == selected:
            return {"ok": True, "status": "unchanged", "revision": current["revision"]}
        options = copy.deepcopy(dict(entry.options))
        options["filter"]["include_entities"] = wanted
        # async_update_entry is HA's synchronous callback. There is deliberately
        # no await from the live revision comparison through this native update.
        self.update_entry(entry, options=options)
        result = self.context(smart_home_entry_id, station_entry_id)
        return {
            "ok": True,
            "status": "complete",
            "revision": result["revision"],
            "preserved_entities": len(selected),
            "added_entities": len(wanted) - len(selected),
        }
