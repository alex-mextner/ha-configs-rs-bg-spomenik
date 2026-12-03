"""Deterministic light policy; no Home Assistant or transport dependencies."""

from __future__ import annotations

import math
from dataclasses import dataclass

MINIMUM_OFF_SECONDS = 300
MINUTES_PER_DAY = 1440
MAX_BRIGHTNESS = 255
MAX_KELVIN = 10_000


@dataclass(frozen=True)
class Profile:
    """Brightness and color temperature for an automatic entry."""

    brightness: int
    kelvin: int


@dataclass(frozen=True)
class Config:
    """Validated timing, brightness limits, and local-time profiles."""

    vacancy_seconds: float = 15
    fade_seconds: float = 1800
    step_seconds: float = 10
    minimum_off_seconds: float = 300
    fade_floor: int = 1
    approach_floor: int = 26
    day_start: int = 360
    evening_start: int = 1200
    night_start: int = 1380
    day: Profile = Profile(179, 4000)
    evening: Profile = Profile(51, 2700)
    night: Profile = Profile(13, 0)

    def __post_init__(self) -> None:
        """Reject timing, profile, and range values outside the contract."""
        durations = (self.vacancy_seconds, self.fade_seconds, self.step_seconds)
        if any(not math.isfinite(value) or value <= 0 for value in durations):
            message = "Durations must be finite and positive"
            raise ValueError(message)
        if (
            not math.isfinite(self.minimum_off_seconds)
            or self.minimum_off_seconds < MINIMUM_OFF_SECONDS
        ):
            message = "Manual off must inhibit for at least 300 seconds"
            raise ValueError(message)
        if (
            not 0
            <= self.day_start
            < self.evening_start
            < self.night_start
            < MINUTES_PER_DAY
        ):
            message = "Profile starts must be ordered within a day"
            raise ValueError(message)
        if (
            not 1 <= self.fade_floor <= MAX_BRIGHTNESS
            or not 1 <= self.approach_floor <= MAX_BRIGHTNESS
        ):
            message = "Brightness floors must be between 1 and 255"
            raise ValueError(message)
        for profile in (self.day, self.evening, self.night):
            if (
                not 1 <= profile.brightness <= MAX_BRIGHTNESS
                or not 0 <= profile.kelvin <= MAX_KELVIN
            ):
                message = "Invalid brightness or color temperature"
                raise ValueError(message)

    def profile(self, minute: int) -> Profile:
        """Select an automatic entry profile from the local minute."""
        if self.day_start <= minute < self.evening_start:
            return self.day
        if self.evening_start <= minute < self.night_start:
            return self.evening
        return self.night


@dataclass(frozen=True)
class Command:
    """One generation-bound target for the remote light."""

    generation: int
    on: bool
    brightness: int | None = None
    kelvin: int | None = None
    reason: str = ""
    automatic: bool = True

    @property
    def key(self) -> tuple[int, bool, int | None, int | None]:
        """Return the requested target identity used for deduplication."""
        return self.generation, self.on, self.brightness, self.kelvin


class Policy:
    """Own visit history and intent; all callers run on one event loop."""

    def __init__(self, config: Config) -> None:
        """Initialize visit history without assuming sensor or bulb state."""
        self.config = config
        self.generation = 0
        self.intent_revision = 0
        self.revision = 0
        self.presence: bool | None = None
        self.approach: bool | None = False
        self.light_on: bool | None = None
        self.brightness: int | None = None
        self.kelvin: int | None = None
        self.vacant_since: float | None = None
        self.vacant_confirmed = False
        self.visit_open = False
        self.suppressed = False
        self.original_visit_done = False
        self.deadline = 0.0
        self.deadline_wall = 0.0
        self.manual_hold = False
        self.manual_pending = False
        self.manual_level: int | None = None
        self.manual_kelvin: int | None = None
        self.entry_pending = False
        self.entry_profile: Profile | None = None
        self.fade_finished = False
        self.fade_start: float | None = None
        self.fade_level = 0
        self.approach_level: int | None = None
        self.mode = "recovery"

    def invalidate(self) -> None:
        """Cancel obsolete work without ending the active semantic intent."""
        self.generation += 1
        self.fade_start = None
        self.fade_finished = False

    def observe_presence(self, *, occupied: bool | None, now: float) -> None:
        """Record valid occupancy or an interruption in radar evidence."""
        if occupied == self.presence:
            return
        self.presence = occupied
        self.vacant_confirmed = False
        self.vacant_since = now if occupied is False else None
        if occupied is not False:
            self.invalidate()
        if occupied is True:
            new_entry = not self.visit_open
            self.entry_pending = not self.manual_hold and (
                self.entry_pending or new_entry
            )
            if new_entry:
                self.entry_profile = None
                if not self.manual_hold:
                    self.intent_revision += 1
            self.visit_open = True

    def observe_light(
        self, *, on: bool | None, brightness: int | None, kelvin: int | None = None
    ) -> None:
        """Record the actuator's reported level and availability."""
        if on is None and self.light_on is not None:
            self.invalidate()
        self.light_on = on
        self.brightness = brightness
        self.kelvin = kelvin
        if on is False:
            self.fade_start = None

    def observe_approach(self, *, active: bool | None, _now: float) -> None:
        """Pause or resume vacancy fading from the latest approach input."""
        if active == self.approach:
            return
        self.approach = active
        self.invalidate()
        self.approach_level = None
        if active is True and self.light_on and self.brightness:
            self.approach_level = max(self.brightness, self.config.approach_floor)

    def manual_off(self, now: float, wall: float) -> None:
        """Latch an explicit HA off request and restart its minimum interval."""
        self.intent_revision += 1
        self.invalidate()
        self.suppressed = True
        self.original_visit_done = self.vacant_confirmed
        self.deadline = now + self.config.minimum_off_seconds
        self.deadline_wall = wall + self.config.minimum_off_seconds
        self.manual_hold = False
        self.entry_pending = False
        self.revision += 1
        self.mode = "manual_off"

    def manual_on(self, now: float, brightness: int | None, kelvin: int | None) -> None:
        """Hold an explicit HA setting until confirmed vacancy."""
        self.intent_revision += 1
        self.invalidate()
        self.suppressed = False
        self.manual_hold = True
        self.manual_pending = True
        self.manual_level = (
            brightness
            if brightness is not None
            else (self.brightness if self.light_on and self.brightness else None)
        )
        self.manual_kelvin = kelvin
        self.entry_pending = False
        if self.presence is False:
            self.vacant_since = now
            self.vacant_confirmed = False
        self.revision += 1
        self.mode = "manual_hold"

    def _confirm_vacancy(self, now: float) -> None:
        if self.vacant_confirmed or self.presence is not False:
            return
        if (
            self.vacant_since is None
            or now - self.vacant_since < self.config.vacancy_seconds
        ):
            return
        self.vacant_confirmed = True
        self.intent_revision += 1
        self.visit_open = False
        self.entry_pending = False
        self.invalidate()
        if self.manual_hold:
            self.manual_hold = False
            self.revision += 1
        if self.suppressed and not self.original_visit_done:
            self.original_visit_done = True
            self.revision += 1

    def _release_suppression(self, now: float) -> None:
        if not self.suppressed or not self.original_visit_done or now < self.deadline:
            return
        self.suppressed = False
        self.intent_revision += 1
        self.invalidate()
        self.entry_pending = self.presence is True
        self.revision += 1

    def _command(
        self,
        *,
        on: bool,
        brightness: int | None = None,
        kelvin: int | None = None,
        reason: str,
        automatic: bool = True,
    ) -> Command:
        return Command(self.generation, on, brightness, kelvin, reason, automatic)

    def tick(self, now: float, _wall: float, minute: int) -> Command | None:
        """Advance time-dependent state and return the current allowed command."""
        self._confirm_vacancy(now)
        self._release_suppression(now)
        if self.light_on is None:
            self.mode = "unavailable"
            return None
        if self.suppressed:
            self.mode = "manual_off"
            return self._command(on=False, reason="manual_off", automatic=False)
        if self.manual_hold:
            return self._manual()
        if self.presence is None:
            self.mode = "unknown"
            return None
        return self._automatic(now, minute)

    def _manual(self) -> Command | None:
        self.mode = "manual_hold"
        if not self.manual_pending:
            return None
        return self._command(
            on=True,
            brightness=self.manual_level,
            kelvin=self.manual_kelvin,
            reason="manual_on",
            automatic=False,
        )

    def _automatic(self, now: float, minute: int) -> Command | None:
        if self.presence is True:
            return self._occupied(minute)
        if self.approach is True:
            return self._approaching()
        if self.approach is None or not self.vacant_confirmed:
            self.mode = "waiting"
            return None
        return self._vacant(now)

    def _occupied(self, minute: int) -> Command | None:
        self.mode = "occupied"
        if not self.entry_pending:
            return None
        if self.entry_profile is None:
            self.entry_profile = self.config.profile(minute)
        profile = self.entry_profile
        return self._command(
            on=True,
            brightness=profile.brightness,
            kelvin=profile.kelvin,
            reason="entry",
        )

    def _approaching(self) -> Command | None:
        self.mode = "approach"
        if not self.light_on or not self.brightness:
            return None
        self.approach_level = max(
            self.approach_level or 0, self.brightness, self.config.approach_floor
        )
        return self._command(on=True, brightness=self.approach_level, reason="approach")

    def _vacant(self, now: float) -> Command | None:
        if self.fade_finished:
            self.mode = "off"
            return self._command(on=False, reason="vacancy_off")
        if not self.light_on:
            self.mode = "off"
            return None
        if self.fade_start is None:
            self.fade_start = now
            self.fade_level = self.brightness or 0
        elapsed = now - self.fade_start
        if elapsed >= self.config.fade_seconds:
            return self._command(on=False, reason="vacancy_off")
        if not self.brightness:
            # Preserve the off deadline without inventing a level for dimming.
            self.fade_level = 0
            self.mode = "waiting_brightness"
            return None
        if self.fade_level == 0:
            # Fresh brightness starts a full fade without a catch-up jump.
            self.fade_start = now
            self.fade_level = self.brightness
            elapsed = 0
        self.mode = "fading"
        elapsed = (elapsed // self.config.step_seconds) * self.config.step_seconds
        fraction = elapsed / self.config.fade_seconds
        floor = min(self.fade_level, self.config.fade_floor)
        level = int(self.fade_level + (floor - self.fade_level) * fraction + 0.5)
        return self._command(on=True, brightness=max(floor, level), reason="fade")

    def accepted(self, command: Command) -> None:
        """Record confirmation of the current command by actuator feedback."""
        if command.generation != self.generation:
            return
        if command.reason == "entry":
            self.entry_pending = False
        elif command.reason == "manual_on":
            self.manual_pending = False
        elif command.reason == "vacancy_off":
            self.fade_finished = True

    def reconcile_accepted(self, command: Command) -> bool:
        """Rearm a current accepted target after disagreeing device feedback."""
        if command.generation != self.generation or self.suppressed:
            return False
        # Keep an open visit's intent through unknown or a brief valid absence.
        # Tick still inhibits automatic writes until valid presence returns;
        # confirmed vacancy closes the visit and clears this entry intent.
        if command.reason == "entry" and self.visit_open and not self.manual_hold:
            self.entry_pending = True
            return True
        if command.reason == "manual_on" and self.manual_hold:
            self.manual_pending = True
            return True
        return False

    def snapshot(self, _now: float, _wall: float) -> dict:
        """Return the manual state persisted across Home Assistant restarts."""
        return {
            "suppressed": self.suppressed,
            "deadline_wall": self.deadline_wall,
            "original_visit_done": self.original_visit_done,
            "manual_hold": self.manual_hold,
            "manual_level": self.manual_level,
            "manual_kelvin": self.manual_kelvin,
        }

    def restore(self, data: dict | None, now: float, wall: float) -> None:
        """Restore manual state without inventing vacancy or replaying an on."""
        if not data:
            return
        self.suppressed = data.get("suppressed") is True
        self.original_visit_done = data.get("original_visit_done") is True
        deadline = data.get("deadline_wall")
        if not isinstance(deadline, (float, int)) or not math.isfinite(deadline):
            deadline = wall + self.config.minimum_off_seconds
        self.deadline_wall = deadline
        self.deadline = now + max(
            0, min(self.config.minimum_off_seconds, deadline - wall)
        )
        self.manual_hold = data.get("manual_hold") is True and not self.suppressed
        level = data.get("manual_level")
        self.manual_level = (
            level if isinstance(level, int) and 1 <= level <= MAX_BRIGHTNESS else None
        )
        kelvin = data.get("manual_kelvin")
        self.manual_kelvin = (
            kelvin if isinstance(kelvin, int) and 0 <= kelvin <= MAX_KELVIN else None
        )
        self.invalidate()
        self.revision += 1
