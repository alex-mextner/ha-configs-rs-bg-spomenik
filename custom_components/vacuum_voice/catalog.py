# Copyright (C) 2026 alex-mextner
"""Derive robot vocabulary from HA registries and the selected Dreame map."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .core import CleanTask, PlanError, Robot, Room, Zone, rectangles

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

BAD_STATES = {"unavailable", "unknown"}
MODE_OPTIONS = {"vacuum_only": "sweeping", "vacuum_and_mop": "sweeping_and_mopping"}


def related(entries: Iterable[Any], owner: Any, domain: str, key: str) -> str | None:
    """Bind a global Dreame entity; segment controls share translation keys."""
    suffix = "_dreame_vacuum"
    if not owner.unique_id.endswith(suffix):
        return None
    unique_id = f"{owner.unique_id.removesuffix(suffix)}_{key}"
    found = [
        entry.entity_id
        for entry in entries
        if entry.device_id == owner.device_id
        and entry.platform == "dreame_vacuum"
        and entry.domain == domain
        and entry.unique_id == unique_id
        and not entry.disabled_by
    ]
    return found[0] if len(found) == 1 else None


def busy_control_is_expected(
    key: str, vacuum: Any, task: CleanTask, robot: Robot | None, *, confirmed: bool
) -> bool:
    """Prove the two pinned Dreame availability phases without changing readiness."""
    if (
        not confirmed
        or not robot
        or robot.entity_id != task.robot_entity_id
        or not robot.map_id
        or robot.map_id != task.map_id
    ):
        return False
    if not vacuum or vacuum.state in {"unknown", "unavailable", "error", "paused"}:
        return False
    expected = {
        "vacuum_only": "Sweeping",
        "vacuum_and_mop": "Sweeping and mopping",
    }.get(task.cleaning_mode)
    attrs = vacuum.attributes
    if (
        expected is None
        or attrs.get("started") is not True
        or attrs.get("customized_cleaning") is not False
        or attrs.get("cleaning_mode") != expected
    ):
        return False
    if key == "customized_cleaning":
        return True
    return (
        key == "cleaning_mode"
        and task.cleaning_mode == "vacuum_and_mop"
        and attrs.get("returning_to_wash") is True
    )


def _names(values: Iterable[Any]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            value.strip()
            for value in values
            if isinstance(value, str) and value.strip()
        )
    )


def _floor_aliases(floor: Any) -> tuple[str, ...]:
    if not floor:
        return ()
    aliases = list(floor.aliases or ())
    level = getattr(floor, "level", None)
    if level is None and floor.name.isdigit():
        level = int(floor.name)
    ordinal = {
        0: "Нулевой",
        1: "Первый",
        2: "Второй",
        3: "Третий",
        4: "Четвертый",
        5: "Пятый",
        6: "Шестой",
        7: "Седьмой",
        8: "Восьмой",
        9: "Девятый",
        10: "Десятый",
    }.get(level)
    if ordinal:
        aliases.extend((f"{ordinal} этаж", f"{level} этаж"))
    return _names(aliases)


def _map(camera: Any, vacuum: Any) -> tuple[str | None, str | None, dict[Any, Any]]:
    if not camera or camera.state in BAD_STATES or not vacuum:
        return None, None, {}
    selected = vacuum.attributes.get("selected_map_id")
    source = camera.attributes.get("saved_map_id") or camera.attributes.get("map_id")
    rooms = camera.attributes.get("rooms")
    if (
        selected is None
        or source is None
        or str(selected) != str(source)
        or not isinstance(rooms, dict)
        or not rooms
    ):
        return None, None, {}
    # Ignore live paths, timestamps and per-room cleaning settings; retain identity
    # and geometry so a remap/room merge invalidates a previously drawn selection.
    geometry = {
        str(key): {
            field: value.get(field)
            for field in ("name", "x0", "y0", "x1", "y1", "x", "y", "center")
            if field in value
        }
        for key, value in rooms.items()
        if isinstance(value, dict)
    }
    fingerprint = hashlib.sha256(
        json.dumps([str(source), geometry], sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:16]
    return f"{source}:{fingerprint}", str(source), rooms


def _area_aliases(
    areas: Mapping[str, Any], floor_id: str | None, name: str
) -> list[str]:
    return [
        alias
        for area in areas.values()
        if area.floor_id == floor_id and area.name.casefold() == name.casefold()
        for alias in (area.aliases or ())
    ]


def _room(
    segment_id: Any,
    value: Any,
    aliases: dict,
    areas: Mapping[str, Any],
    floor_id: str | None,
) -> Room | None:
    if (
        not str(segment_id).isdigit()
        or not isinstance(value, dict)
        or value.get("visibility") is False
    ):
        return None
    name = value.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    names = [
        *aliases.get(str(segment_id), aliases.get(int(segment_id), [])),
        *_area_aliases(areas, floor_id, name),
    ]
    return Room(int(segment_id), name, _names(names))


def _rooms(
    raw: dict[Any, Any],
    config: dict[str, Any],
    areas: Mapping[str, Any],
    floor_id: str | None,
) -> tuple[Room, ...]:
    result = []
    for segment_id, value in raw.items():
        room = _room(segment_id, value, config.get("room_aliases", {}), areas, floor_id)
        if room:
            result.append(room)
    return tuple(result)


def _zones(config: dict[str, Any], source_map_id: str | None) -> tuple[Zone, ...]:
    result = []
    for key, value in config.get("zones", {}).items():
        if source_map_id is None or str(value.get("map_id")) != source_map_id:
            continue
        try:
            zone = rectangles(value.get("zone"))
        except PlanError:
            continue
        result.append(
            Zone(
                str(key),
                value.get("name", str(key)),
                zone,
                _names(value.get("aliases", [])),
            )
        )
    return tuple(result)


def _override_off(
    entries: list[Any], get_state: Callable, device_id: str, domain: str, key: str
) -> bool:
    candidates = [
        entry
        for entry in entries
        if entry.device_id == device_id
        and entry.platform == "dreame_vacuum"
        and entry.domain == domain
        and (entry.translation_key == key or entry.unique_id.endswith(f"_{key}"))
    ]
    if not candidates:
        return True
    state = get_state(candidates[0].entity_id) if len(candidates) == 1 else None
    return bool(state and state.state == "off")


def _modes(get_state: Callable, mode_id: str | None) -> tuple[str, ...]:
    mode = get_state(mode_id) if mode_id else None
    if not mode or mode.state in BAD_STATES:
        return ()
    options = mode.attributes.get("options", [])
    return tuple(key for key, option in MODE_OPTIONS.items() if option in options)


def controls_ready(entries: list[Any], get_state: Callable, entry: Any) -> bool:
    """Wait for usable global controls without swallowing map preflight failures."""
    mode_id = related(entries, entry, "select", "cleaning_mode")
    overrides = (("switch", "customized_cleaning"), ("select", "cleangenius"))
    return bool(_modes(get_state, mode_id)) and all(
        _override_off(entries, get_state, entry.device_id, domain, key)
        for domain, key in overrides
    )


def _reason(  # noqa: PLR0913 - explicit registry/state boundary
    entries: list[Any],
    get_state: Callable,
    entry: Any,
    vacuum: Any,
    map_id: str | None,
    *,
    mode_id: str | None,
) -> str:
    if not vacuum or vacuum.state in BAD_STATES:
        return "Пылесос недоступен."
    if not map_id:
        return "Нет достоверной текущей карты Dreame."
    if vacuum.state not in {"idle", "docked"}:
        return "Пылесос уже занят или приостановлен."
    if not _modes(get_state, mode_id):
        return "Нет доступного режима сухой или совместной влажной уборки."
    overrides = (("switch", "customized_cleaning"), ("select", "cleangenius"))
    if not all(
        _override_off(entries, get_state, entry.device_id, domain, key)
        for domain, key in overrides
    ):
        return (
            "Отключите индивидуальные настройки комнат и CleanGenius "
            "перед запуском голосовой уборки."
        )
    return ""


@dataclass
class CatalogSources:
    """Keep read-only HA registries together while assembling each robot."""

    entries: list[Any]
    get_state: Callable
    devices: Mapping[str, Any]
    areas: Mapping[str, Any]
    floors: Mapping[str, Any]
    config: dict[str, Any]


def _map_entity(
    sources: CatalogSources, entry: Any, config: dict[str, Any]
) -> str | None:
    configured = config.get("map_entity_id")
    if not configured:
        return related(sources.entries, entry, "camera", "map")
    same = [
        item
        for item in sources.entries
        if item.entity_id == configured
        and item.device_id == entry.device_id
        and item.platform == "dreame_vacuum"
        and item.domain == "camera"
        and not item.disabled_by
    ]
    return configured if len(same) == 1 else None


def _history_entity(sources: CatalogSources, entry: Any) -> str | None:
    entity_id = related(sources.entries, entry, "sensor", "cleaning_history")
    history = sources.get_state(entity_id) if entity_id else None
    return entity_id if history and history.state not in BAD_STATES else None


def _robot(entry: Any, sources: CatalogSources) -> Robot | None:
    device = sources.devices.get(entry.device_id)
    vacuum = sources.get_state(entry.entity_id)
    if not device:
        return None
    override = sources.config.get(entry.entity_id, {})
    names = _names(
        [
            device.name_by_user,
            entry.name,
            vacuum.attributes.get("friendly_name") if vacuum else None,
            device.name,
            entry.original_name,
        ]
    )
    name = names[0] if names else entry.entity_id
    area = sources.areas.get(entry.area_id or device.area_id)
    floor_id = area.floor_id if area else None
    floor = sources.floors.get(floor_id)
    map_entity = _map_entity(sources, entry, override)
    camera = sources.get_state(map_entity) if map_entity else None
    map_id, source_map_id, raw_rooms = _map(camera, vacuum)
    expected_map = override.get("saved_map_id")
    if expected_map is not None and str(expected_map) != source_map_id:
        map_id, source_map_id, raw_rooms = None, None, {}
    mode_id = related(sources.entries, entry, "select", "cleaning_mode")
    reason = _reason(
        sources.entries, sources.get_state, entry, vacuum, map_id, mode_id=mode_id
    )
    return Robot(
        entity_id=entry.entity_id,
        name=name,
        aliases=_names(
            [*names[1:], *(entry.aliases or ()), *override.get("aliases", [])]
        ),
        floor=override.get("floor", floor.name if floor else ""),
        floor_aliases=_names(
            [*_floor_aliases(floor), *override.get("floor_aliases", [])]
        ),
        rooms=_rooms(raw_rooms, override, sources.areas, floor_id),
        zones=_zones(override, source_map_id),
        map_id=map_id,
        source_map_id=source_map_id,
        map_entity_id=map_entity,
        mode_entity_id=mode_id,
        modes=_modes(sources.get_state, mode_id),
        history_entity_id=_history_entity(sources, entry),
        available=bool(vacuum and vacuum.state not in BAD_STATES),
        ready=not reason,
        reason=reason,
    )


def _vacuum_entry(entry: Any) -> bool:
    return (
        entry.domain == "vacuum"
        and entry.platform == "dreame_vacuum"
        and not entry.disabled_by
        and bool(entry.device_id)
    )


def build_catalog(  # noqa: PLR0913 - distinct read-only registries
    entries: Iterable[Any],
    get_state: Callable,
    devices: Mapping[str, Any],
    areas: Mapping[str, Any],
    floors: Mapping[str, Any],
    *,
    config: dict[str, Any],
) -> tuple[Robot, ...]:
    """Never invent a robot, room ID, selected map, or cleaning-mode capability."""
    sources = CatalogSources(list(entries), get_state, devices, areas, floors, config)
    result = []
    for entry in sources.entries:
        if not _vacuum_entry(entry):
            continue
        robot = _robot(entry, sources)
        if robot:
            result.append(robot)
    return tuple(result)
