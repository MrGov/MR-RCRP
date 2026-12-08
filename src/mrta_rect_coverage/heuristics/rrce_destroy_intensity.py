"""RRCE external destroy-size control, shared by upper and lower searches.

Counts completed children/moves, not elapsed time. No RNG or LLM involved.
The native solver still owns task selection, acceptance, LS and time checks.
"""
from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class DestroyIntensityPolicy:
    base: float = .2
    thresholds: tuple[int, ...] = (20, 40)
    levels: tuple[float, ...] = (.3, .4)
    pulse_width_moves: int | None = None
    repeat_period_moves: int | None = None

    def __post_init__(self):
        if len(self.thresholds) != len(self.levels):
            raise ValueError('Destroy intensity thresholds and levels must match')
        if any(type(x) is not int or x <= 0 for x in self.thresholds):
            raise ValueError('Stagnation thresholds must be positive integers')
        if tuple(sorted(set(self.thresholds))) != self.thresholds:
            raise ValueError('Stagnation thresholds must strictly increase')
        fractions = (self.base, *self.levels)
        if any(not math.isfinite(x) or not 0 < x <= 1 for x in fractions):
            raise ValueError('Destroy intensity fractions must be in (0,1]')
        if tuple(sorted(fractions)) != fractions:
            raise ValueError('Destroy intensity fractions must not decrease')
        width, period = self.pulse_width_moves, self.repeat_period_moves
        if (width is None) != (period is None):
            raise ValueError('Specify both pulse width and repeat period')
        if width is not None:
            if type(width) is not int or type(period) is not int or width < 1 or period < 1:
                raise ValueError('Pulse width and repeat period must be positive integers')
            if not self.thresholds:
                raise ValueError('Pulse schedule requires at least one threshold')
            if any(b-a < width for a,b in zip(self.thresholds, self.thresholds[1:])):
                raise ValueError('Destroy pulses must not overlap')
            if self.thresholds[-1] + width > self.thresholds[0] + period:
                raise ValueError('Destroy pulses must fit inside the repeat period')

    @classmethod
    def from_config(cls, config):
        # Empty threshold/level arrays retain the original fixed fraction.
        # Legacy schedules without pulse fields retain their earlier semantics.
        schedule = config.get('destroy_intensity', {})
        return cls(float(config['destroy_fraction']),
                   tuple(schedule.get('stagnation_moves', (20, 40))),
                   tuple(float(x) for x in schedule.get('fractions', (.3, .4))),
                   schedule.get('pulse_width_moves'),
                   schedule.get('repeat_period_moves'))

    def fraction(self, stagnation_moves):
        if self.pulse_width_moves is not None:
            first = self.thresholds[0]
            if stagnation_moves < first:
                return self.base
            position = first + (stagnation_moves - first) % self.repeat_period_moves
            for threshold, level in zip(self.thresholds, self.levels):
                if threshold <= position < threshold + self.pulse_width_moves:
                    return level
            return self.base
        value = self.base
        for threshold, level in zip(self.thresholds, self.levels):
            if stagnation_moves < threshold:
                break
            value = level
        return value

    def count(self, task_count, stagnation_moves):
        if task_count < 1:
            raise ValueError('A nonempty task instance is required')
        return min(task_count, max(1, int(self.fraction(stagnation_moves) * task_count)))


@dataclass
class DestroyIntensityState:
    policy: DestroyIntensityPolicy
    stagnation_moves: int = 0

    @property
    def fraction(self):
        return self.policy.fraction(self.stagnation_moves)

    def count(self, task_count):
        return self.policy.count(task_count, self.stagnation_moves)

    def observe(self, improved: bool):
        self.stagnation_moves = 0 if improved else self.stagnation_moves + 1
