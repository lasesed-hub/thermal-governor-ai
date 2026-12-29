"""Hysteresis controller that turns temperature readings into a protection level.

Levels (in escalating order)::

    NORMAL  -> just watch
    WARN    -> log a warning, keep working
    THROTTLE-> lower the priority of targeted worker processes (if --apply)
    PAUSE   -> suspend targeted worker processes (if --apply) until cooled

Escalation is immediate; de-escalation is deliberately sticky (hysteresis):

* from PAUSE  the level drops only once the temperature is <= ``resume_c``
* from THROTTLE / WARN the level drops only once the temperature is below the
  threshold that triggered it by at least ``hysteresis_c`` degrees

If a sensor fails, the previous level is held (fail-safe: we never resume or
escalate based on missing data).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Callable, Dict, Iterable, List, Optional

from .sensors import Reading

__all__ = [
    "Level",
    "KindPolicy",
    "Policy",
    "Decision",
    "Governor",
    "DEFAULT_POLICY",
    "level_name",
    "mode_for_level",
]


class Level(IntEnum):
    NORMAL = 0
    WARN = 1
    THROTTLE = 2
    PAUSE = 3

    @property
    def label(self) -> str:
        return self.name


def level_name(level: int) -> str:
    return Level(int(level)).label


def mode_for_level(level: Level) -> str:
    """Map a protection level to the desired process mode."""
    if level == Level.PAUSE:
        return "paused"
    if level == Level.THROTTLE:
        return "throttled"
    return "running"


@dataclass(frozen=True)
class KindPolicy:
    """Temperature thresholds (degrees Celsius) for one device class."""

    warn_c: float
    throttle_c: float
    pause_c: float
    resume_c: float

    def validate(self, kind: str = "device") -> None:
        if not (self.resume_c < self.pause_c):
            raise ValueError(f"{kind}: resume temperature ({self.resume_c}) must be below pause ({self.pause_c})")
        if not (self.warn_c < self.throttle_c < self.pause_c):
            raise ValueError(
                f"{kind}: thresholds must satisfy warn < throttle < pause "
                f"(got {self.warn_c} / {self.throttle_c} / {self.pause_c})"
            )

    def as_dict(self) -> dict:
        return {
            "warn_c": self.warn_c,
            "throttle_c": self.throttle_c,
            "pause_c": self.pause_c,
            "resume_c": self.resume_c,
        }


@dataclass(frozen=True)
class Policy:
    cpu: KindPolicy = KindPolicy(warn_c=75.0, throttle_c=80.0, pause_c=85.0, resume_c=72.0)
    gpu: KindPolicy = KindPolicy(warn_c=72.0, throttle_c=77.0, pause_c=82.0, resume_c=70.0)
    hysteresis_c: float = 2.0

    def validate(self) -> None:
        self.cpu.validate("cpu")
        self.gpu.validate("gpu")
        if self.hysteresis_c < 0:
            raise ValueError("hysteresis_c must be >= 0")

    def for_kind(self, kind: str) -> Optional[KindPolicy]:
        if kind == "cpu":
            return self.cpu
        if kind == "gpu":
            return self.gpu
        return None

    def as_dict(self) -> dict:
        return {
            "cpu": self.cpu.as_dict(),
            "gpu": self.gpu.as_dict(),
            "hysteresis_c": self.hysteresis_c,
        }


DEFAULT_POLICY = Policy()


@dataclass
class Decision:
    """Result of one :meth:`Governor.update` call."""

    timestamp: float
    level: Level
    previous: Level
    changed: bool
    max_temp_c: Optional[float]
    kind_levels: Dict[str, Level]
    kind_temps: Dict[str, float]
    reasons: List[str]
    readings: List[Reading]
    degraded: bool = False

    @property
    def mode(self) -> str:
        return mode_for_level(self.level)

    def as_dict(self) -> dict:
        return {
            "timestamp": round(self.timestamp, 3),
            "level": self.level.label,
            "previous": self.previous.label,
            "changed": self.changed,
            "max_temp_c": self.max_temp_c,
            "kind_levels": {k: v.label for k, v in self.kind_levels.items()},
            "kind_temps": {k: round(v, 1) for k, v in self.kind_temps.items()},
            "reasons": list(self.reasons),
            "degraded": self.degraded,
            "readings": [r.as_dict() for r in self.readings],
        }


class Governor:
    """Stateful hysteresis controller.

    Parameters
    ----------
    policy:
        Thresholds for CPU / GPU.
    clock:
        Monotonic clock returning seconds; injectable for deterministic tests.
    """

    def __init__(self, policy: Optional[Policy] = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.policy = policy or DEFAULT_POLICY
        self.policy.validate()
        self._clock = clock
        self._kind_levels: Dict[str, Level] = {"cpu": Level.NORMAL, "gpu": Level.NORMAL}
        self._level: Level = Level.NORMAL
        self._history: List[Decision] = []

    # -- state inspection -------------------------------------------------- #
    @property
    def level(self) -> Level:
        return self._level

    @property
    def history(self) -> List[Decision]:
        """All decisions so far (bounded to the last 10,000)."""
        return list(self._history)

    def reset(self) -> None:
        self._kind_levels = {"cpu": Level.NORMAL, "gpu": Level.NORMAL}
        self._level = Level.NORMAL

    # -- core logic -------------------------------------------------------- #
    def _evaluate_kind(self, kind: str, temp: float, current: Level) -> tuple:
        """Return (new_level, reason)."""
        pol = self.policy.for_kind(kind)
        if pol is None:
            return current, ""
        hyst = self.policy.hysteresis_c

        if temp >= pol.pause_c:
            return Level.PAUSE, f"{kind} {temp:.1f}°C >= pause {pol.pause_c:g}°C"
        if temp >= pol.throttle_c:
            candidate = Level.THROTTLE
            if candidate > current:
                return candidate, f"{kind} {temp:.1f}°C >= throttle {pol.throttle_c:g}°C"
        elif temp >= pol.warn_c:
            candidate = Level.WARN
            if candidate > current:
                return candidate, f"{kind} {temp:.1f}°C >= warn {pol.warn_c:g}°C"

        # Holding / de-escalating
        if current == Level.PAUSE:
            if temp <= pol.resume_c:
                return Level.NORMAL, f"{kind} {temp:.1f}°C <= resume {pol.resume_c:g}°C (resuming)"
            return Level.PAUSE, f"{kind} {temp:.1f}°C still above resume {pol.resume_c:g}°C (holding pause)"

        if current == Level.THROTTLE:
            if temp <= pol.throttle_c - hyst:
                if temp >= pol.warn_c:
                    return Level.WARN, f"{kind} {temp:.1f}°C <= throttle-hysteresis {pol.throttle_c - hyst:g}°C (easing)"
                return Level.NORMAL, f"{kind} {temp:.1f}°C <= throttle-hysteresis {pol.throttle_c - hyst:g}°C (easing)"
            return Level.THROTTLE, f"{kind} {temp:.1f}°C within throttle band (holding)"

        if current == Level.WARN:
            if temp <= pol.warn_c - hyst:
                return Level.NORMAL, f"{kind} {temp:.1f}°C <= warn-hysteresis {pol.warn_c - hyst:g}°C (back to normal)"
            return Level.WARN, f"{kind} {temp:.1f}°C within warn band (holding)"

        # NORMAL: warn already checked above
        return Level.NORMAL, ""

    def update(self, readings: Iterable[Reading]) -> Decision:
        now = self._clock()
        reading_list = list(readings)
        reasons: List[str] = []
        degraded = False

        # Aggregate the hottest valid reading per kind.
        hottest: Dict[str, Reading] = {}
        for r in reading_list:
            if r.kind not in ("cpu", "gpu"):
                continue
            if not (-40.0 <= r.temp_c <= 200.0):
                reasons.append(f"ignored implausible reading {r.sensor}: {r.temp_c}°C")
                continue
            prev = hottest.get(r.kind)
            if prev is None or r.temp_c > prev.temp_c:
                hottest[r.kind] = r

        if not hottest:
            degraded = True
            reasons.append("no valid readings — holding previous state")

        new_kind_levels: Dict[str, Level] = dict(self._kind_levels)
        kind_temps: Dict[str, float] = {}
        for kind in ("cpu", "gpu"):
            if kind not in hottest:
                if kind in self._kind_levels:
                    # Hold this kind's state when it has no sensor today.
                    kind_temps.pop(kind, None)
                continue
            temp = hottest[kind].temp_c
            kind_temps[kind] = temp
            current = self._kind_levels.get(kind, Level.NORMAL)
            new_level, reason = self._evaluate_kind(kind, temp, current)
            new_kind_levels[kind] = new_level
            if reason:
                reasons.append(reason)
            elif current == Level.NORMAL and new_level == Level.NORMAL:
                reasons.append(f"{kind} {temp:.1f}°C normal")

        overall = max(new_kind_levels.values()) if new_kind_levels else Level.NORMAL
        previous = self._level
        changed = overall != previous
        self._kind_levels = new_kind_levels
        self._level = overall

        max_temp: Optional[float] = max(kind_temps.values()) if kind_temps else None
        decision = Decision(
            timestamp=now,
            level=overall,
            previous=previous,
            changed=changed,
            max_temp_c=max_temp,
            kind_levels=dict(new_kind_levels),
            kind_temps=kind_temps,
            reasons=reasons,
            readings=reading_list,
            degraded=degraded,
        )
        self._history.append(decision)
        if len(self._history) > 10000:
            del self._history[:5000]
        return decision
