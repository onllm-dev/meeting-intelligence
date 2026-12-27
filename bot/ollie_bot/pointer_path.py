# SPDX-License-Identifier: AGPL-3.0-only
"""Human-looking pointer movement for real X11 input.

Pure standard library and no recorded data. A move is modelled as a
minimum-jerk trajectory (smooth, bell-shaped speed that starts and ends near
zero) from the current pointer position to a landing point inside the target.
The duration follows Fitts' law, the path bows slightly off the straight line,
and a little tapered noise is added so no two moves are the same. The result is
a list of relative steps at randomised 5 to 20 ms intervals, the way a 60 to
200 Hz mouse reports motion.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

# Fitts' law, T = A + B * log2(D / W + 1), in seconds.
FITTS_A_S = 0.12
FITTS_B_S = 0.11
MIN_MOVE_S = 0.15
MAX_MOVE_S = 1.3

STEP_MIN_S = 0.005
STEP_MAX_S = 0.020

PAUSE_MIN_S = 0.03
PAUSE_MAX_S = 0.15
HOLD_MIN_S = 0.04
HOLD_MAX_S = 0.12

# Landing spread: a Gaussian around the centre, kept inside an inner margin.
LANDING_SIGMA = 0.17
LANDING_MARGIN = 0.15
TINY_TARGET_PX = 8

# Peak sideways bow as a fraction of the distance, and its absolute cap.
BOW_MAX_FRACTION = 0.08
BOW_MAX_PX = 60.0
NOISE_PX = 0.6


@dataclass
class PointerPath:
    """One planned move and click.

    `steps` holds (delay_s, dx, dy): wait delay_s, then move by (dx, dy).
    `end` is where the steps finish, relative moves summed onto the start.
    """

    start: tuple[int, int]
    end: tuple[int, int]
    steps: list[tuple[float, int, int]] = field(default_factory=list)
    pause_before_press: float = 0.0
    press_hold: float = 0.0

    @property
    def duration(self) -> float:
        return sum(step[0] for step in self.steps)


def minimum_jerk(tau: float) -> float:
    """Normalised position along a minimum-jerk move, tau in [0, 1]."""
    tau = min(1.0, max(0.0, tau))
    return tau ** 3 * (10.0 - 15.0 * tau + 6.0 * tau * tau)


def fitts_duration(distance: float, width: float) -> float:
    """Movement time in seconds for a distance and a target width in pixels."""
    width = max(1.0, width)
    seconds = FITTS_A_S + FITTS_B_S * math.log2(distance / width + 1.0)
    return min(MAX_MOVE_S, max(MIN_MOVE_S, seconds))


class PointerPathGenerator:
    def __init__(self, screen_size: tuple[int, int], rng: random.Random | None = None):
        self.width = int(screen_size[0])
        self.height = int(screen_size[1])
        self.rng = rng or random.Random()

    def _clamp(self, x: float, y: float) -> tuple[int, int]:
        cx = min(self.width - 1, max(0, int(round(x))))
        cy = min(self.height - 1, max(0, int(round(y))))
        return cx, cy

    def start_position(self) -> tuple[int, int] | None:
        """A plausible resting point in the lower middle of the screen."""
        if self.width <= 0 or self.height <= 0:
            return None
        x = self.rng.uniform(0.35, 0.65) * self.width
        y = self.rng.uniform(0.62, 0.88) * self.height
        return self._clamp(x, y)

    def landing_point(self, rect: tuple[int, int, int, int]) -> tuple[int, int] | None:
        """A random point in the rectangle, biased to its centre."""
        left, top, right, bottom = (int(v) for v in rect)
        left, top = max(0, left), max(0, top)
        right, bottom = min(self.width - 1, right), min(self.height - 1, bottom)
        if right < left or bottom < top:
            return None
        return (self._axis_point(left, right), self._axis_point(top, bottom))

    def _axis_point(self, low: int, high: int) -> int:
        span = high - low
        if span <= 0:
            return low
        centre = (low + high) / 2.0
        if span < TINY_TARGET_PX:
            inner_low, inner_high = low, high
        else:
            margin = span * LANDING_MARGIN
            inner_low, inner_high = low + margin, high - margin
        value = self.rng.gauss(centre, span * LANDING_SIGMA)
        value = min(inner_high, max(inner_low, value))
        return int(min(high, max(low, round(value))))

    def path(self, current: tuple[int, int],
             rect: tuple[int, int, int, int]) -> PointerPath | None:
        """Plan a move from `current` to a point inside `rect`, or None."""
        try:
            return self._path(current, rect)
        except (ValueError, TypeError, OverflowError):
            return None

    def _path(self, current, rect) -> PointerPath | None:
        if self.width <= 0 or self.height <= 0:
            return None
        start = self._clamp(current[0], current[1])
        end = self.landing_point(rect)
        if end is None:
            return None
        left, top, right, bottom = rect
        target_size = max(1.0, min(right - left + 1, bottom - top + 1))
        dx_total = end[0] - start[0]
        dy_total = end[1] - start[1]
        distance = math.hypot(dx_total, dy_total)

        duration = fitts_duration(distance, target_size) * self.rng.uniform(0.9, 1.1)
        duration = min(MAX_MOVE_S, max(MIN_MOVE_S, duration))

        # Unit normal to the straight line, for the sideways bow.
        if distance > 0:
            nx, ny = -dy_total / distance, dx_total / distance
        else:
            nx, ny = 0.0, 0.0
        bow = (self.rng.uniform(0.25, 1.0) * BOW_MAX_FRACTION * distance
               * self.rng.choice((-1.0, 1.0)))
        bow = max(-BOW_MAX_PX, min(BOW_MAX_PX, bow))
        # Skew the bow peak a little so it is not always at the midpoint.
        skew = self.rng.uniform(-0.15, 0.15)

        times = []
        elapsed = 0.0
        while True:
            elapsed += self.rng.uniform(STEP_MIN_S, STEP_MAX_S)
            if elapsed >= duration:
                break
            times.append(elapsed)
        times.append(duration)

        steps: list[tuple[float, int, int]] = []
        previous = start
        previous_time = 0.0
        carried_delay = 0.0
        for index, moment in enumerate(times):
            delay = moment - previous_time
            previous_time = moment
            if index == len(times) - 1:
                point = end
            else:
                tau = moment / duration
                progress = minimum_jerk(tau)
                envelope = math.sin(math.pi * min(1.0, max(0.0, tau + skew * tau * (1 - tau))))
                taper = math.sin(math.pi * tau)
                x = (start[0] + dx_total * progress + nx * bow * envelope
                     + self.rng.gauss(0.0, NOISE_PX) * taper)
                y = (start[1] + dy_total * progress + ny * bow * envelope
                     + self.rng.gauss(0.0, NOISE_PX) * taper)
                point = self._clamp(x, y)
            step_dx = point[0] - previous[0]
            step_dy = point[1] - previous[1]
            if step_dx == 0 and step_dy == 0:
                carried_delay += delay
                continue
            steps.append((delay + carried_delay, step_dx, step_dy))
            carried_delay = 0.0
            previous = point

        return PointerPath(
            start=start,
            end=end,
            steps=steps,
            pause_before_press=self.rng.uniform(PAUSE_MIN_S, PAUSE_MAX_S),
            press_hold=self.rng.uniform(HOLD_MIN_S, HOLD_MAX_S),
        )
