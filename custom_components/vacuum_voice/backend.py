# Copyright (C) 2026 alex-mextner
# ruff: noqa: RUF001 - User-facing responses intentionally contain Russian text.
"""The only module allowed to issue physical robot commands."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    floor_registry as fr,
)
from homeassistant.helpers.event import async_track_state_change_event

from .catalog import MODE_OPTIONS, build_catalog, controls_ready
from .core import CleanTask, PlanError, Robot, fail, structured_task
from .map_identity import saved_map_identity

if TYPE_CHECKING:
    from collections.abc import Callable

MODE_CONFIRM_TIMEOUT = 2


class HABackend:
    """Use registry-bound entities and the pinned Dreame service contract."""

    def __init__(self, hass: HomeAssistant, robots: dict[str, Any]) -> None:
        """Bind the authenticated Home Assistant service boundary."""
        self.hass, self.robots = hass, robots

    @callback
    def catalog(self) -> tuple[Robot, ...]:
        """Read current registries and state; never persist a stale room lookup."""
        registry = er.async_get(self.hass)
        coordinators = self.hass.data.get("dreame_vacuum", {})
        identities = {}
        for entry in registry.entities.values():
            if entry.domain != "vacuum" or entry.platform != "dreame_vacuum":
                continue
            state = self.hass.states.get(entry.entity_id)
            identity = saved_map_identity(
                coordinators.get(entry.config_entry_id),
                state.attributes.get("selected_map_id") if state else None,
            )
            if identity:
                identities[entry.entity_id] = identity
        return build_catalog(
            registry.entities.values(),
            self.hass.states.get,
            dr.async_get(self.hass).devices,
            ar.async_get(self.hass).areas,
            fr.async_get(self.hass).floors,
            config=self.robots,
            map_identities=identities,
        )

    @callback
    def _permission_targets(self, tasks: list[CleanTask]) -> set[str]:
        """Include only registry-bound controls this plan will actually change."""
        targets = {task.robot_entity_id for task in tasks}
        targets.update(
            robot.mode_entity_id
            for robot in self.catalog()
            if robot.entity_id in targets and robot.mode_entity_id
        )
        powered = {
            task.robot_entity_id for task in tasks if task.suction_level is not None
        }
        targets.update(
            robot.suction_entity_id
            for robot in self.catalog()
            if robot.entity_id in powered and robot.suction_entity_id
        )
        return targets

    async def authorize(self, tasks: list[CleanTask], context: Context | None) -> None:
        """Apply HA entity permissions to the entire plan, including mode controls."""
        if context is None or context.user_id is None:
            return  # Trusted HA automations and our separately authenticated skill.
        user = await self.hass.auth.async_get_user(context.user_id)
        targets = self._permission_targets(tasks)
        if (
            user is None
            or not user.is_active
            or any(
                not user.permissions.check_entity(entity_id, POLICY_CONTROL)
                for entity_id in targets
            )
        ):
            fail("unauthorized", "Нет разрешения управлять выбранным пылесосом.")

    @callback
    def preflight(self, task: CleanTask) -> None:
        """Reject unavailable modes, map changes, overrides and missing services."""
        robots = self.catalog()
        robot = next(
            (item for item in robots if item.entity_id == task.robot_entity_id), None
        )
        if not robot or not robot.ready:
            msg = "not_ready"
            raise PlanError(msg, robot.reason if robot else "Пылесос не найден.")
        if not task.map_id or task.map_id != robot.map_id:
            msg = "stale_map"
            raise PlanError(msg, "Карта изменилась. Выберите комнаты или зону заново.")
        structured_task(
            robots,
            task.robot_entity_id,
            task.cleaning_mode,
            task.target_type,
            segments=task.segments,
            zone=task.zone,
            suction_level=task.suction_level,
        )
        domain, service, _ = self._service(task)
        if not self.hass.services.has_service(
            "select", "select_option"
        ) or not self.hass.services.has_service(domain, service):
            msg = "service_unavailable"
            raise PlanError(msg, "Сервис уборки Dreame еще не готов.")

    @staticmethod
    def _service(task: CleanTask) -> tuple[str, str, dict[str, Any]]:
        if task.target_type == "segments":
            return (
                "dreame_vacuum",
                "vacuum_clean_segment",
                {"segments": list(task.segments)},
            )
        if task.target_type == "zone":
            return (
                "dreame_vacuum",
                "vacuum_clean_zone",
                {"zone": [list(rect) for rect in task.zone]},
            )
        return "vacuum", "start", {}

    async def _set_control(  # noqa: PLR0913 - control confirmation boundary
        self,
        entity_id: str,
        target: str,
        task: CleanTask,
        valid: Callable[[], bool],
        *,
        context: Context | None,
        control: str,
    ) -> None:
        """Confirm one native selector under the engine's existing start deadline."""
        confirmed = asyncio.Event()

        @callback
        def changed(_event: Any) -> None:
            state = self.hass.states.get(entity_id)
            if state and state.state == target:
                confirmed.set()

        unsubscribe = async_track_state_change_event(self.hass, [entity_id], changed)
        try:
            if not valid():
                fail("cancelled", "Очередь отменена до запуска.")
            self.preflight(task)
            await self.hass.services.async_call(
                "select",
                "select_option",
                {"entity_id": entity_id, "option": target},
                blocking=True,
                context=context,
            )
            changed(None)
            try:
                await asyncio.wait_for(confirmed.wait(), MODE_CONFIRM_TIMEOUT)
            except TimeoutError as error:
                message = (
                    "Режим уборки не подтвержден; запуск отменен."
                    if control == "mode"
                    else "Мощность не подтверждена; запуск отменен."
                )
                code = f"{control}_unconfirmed"
                raise PlanError(code, message) from error
            if not valid():
                fail("cancelled", "Очередь отменена до запуска.")
            self.preflight(task)
        finally:
            unsubscribe()

    async def dispatch(
        self,
        task: CleanTask,
        valid: Callable[[], bool],
        *,
        context: Context | None = None,
    ) -> None:
        """Confirm chosen mode/power and revalidate after awaits before start."""
        await self.authorize([task], context)
        self.preflight(task)
        robot = next(
            robot for robot in self.catalog() if robot.entity_id == task.robot_entity_id
        )
        target = MODE_OPTIONS[task.cleaning_mode]
        try:
            await self._set_control(
                robot.mode_entity_id,
                target,
                task,
                valid,
                context=context,
                control="mode",
            )
            if task.suction_level is not None:
                await self._set_control(
                    robot.suction_entity_id,
                    task.suction_level,
                    task,
                    valid,
                    context=context,
                    control="suction",
                )
            if not valid():
                fail("cancelled", "Очередь отменена до запуска.")
            self.preflight(task)
            mode = self.hass.states.get(robot.mode_entity_id)
            if not mode or mode.state != target:
                fail(
                    "mode_changed",
                    "Режим изменился перед запуском. Уборка не запущена.",
                )
            if task.suction_level is not None:
                suction = self.hass.states.get(robot.suction_entity_id)
                if not suction or suction.state != task.suction_level:
                    fail(
                        "suction_changed",
                        "Мощность изменилась перед запуском. Уборка не запущена.",
                    )
            domain, service, data = self._service(task)
            await self.hass.services.async_call(
                domain,
                service,
                {"entity_id": task.robot_entity_id, **data},
                blocking=True,
                context=context,
            )
        except HomeAssistantError as error:
            msg = "service_failed"
            raise PlanError(
                msg,
                "Пылесос отклонил команду. Проверьте его состояние в Home Assistant.",
            ) from error

    @callback
    def history(self, entity_id: str) -> dict[str, Any]:
        """Read the diagnostic sensor's already-cached successful/failed job records."""
        robot = next(
            (item for item in self.catalog() if item.entity_id == entity_id), None
        )
        state = (
            self.hass.states.get(robot.history_entity_id)
            if robot and robot.history_entity_id
            else None
        )
        return dict(state.attributes) if state else {}

    @callback
    def is_idle(self, entity_id: str, *, require_controls: bool = True) -> bool:
        """Check readiness separately from proof of successful completion."""
        state = self.hass.states.get(entity_id)
        if not state or state.state not in {"idle", "docked"}:
            return False
        if not require_controls:
            return True
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        return bool(
            entry
            and controls_ready(
                list(registry.entities.values()), self.hass.states.get, entry
            )
        )
