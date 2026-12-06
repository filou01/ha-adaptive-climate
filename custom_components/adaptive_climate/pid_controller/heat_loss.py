"""Short-term room temperature projection for hydronic heat loss compensation."""

from __future__ import annotations

import math
from collections import deque

SAMPLE_INTERVAL = 5 * 60
RECENT_TREND = 15 * 60
MIN_TREND_HISTORY = 30 * 60
MAX_TREND_HISTORY = 60 * 60


class HeatLossPrediction:
    """Keep enough recent measurements to distinguish cooling from a transient dip."""

    def __init__(self) -> None:
        self._samples: deque[tuple[float, float]] = deque()
        self._target: float | None = None

    def reset(self) -> None:
        """Discard the forecast after a break in normal temperature control."""
        self._samples.clear()
        self._target = None

    def weight(self, now: float, temperature: float, target: float, tolerance: float, lead: float) -> float:
        """Return the usable fraction of heat loss compensation above the target.

        Time and lead are in seconds. Use the smaller of the recent and
        sustained cooling rates, then fade to zero as the available temperature
        margin approaches the expected cooling before more heat can arrive.
        """
        if not math.isfinite(temperature) or not math.isfinite(target):
            self.reset()
            return 0.0
        if target != self._target or (self._samples and not 0 <= now - self._samples[-1][0] <= RECENT_TREND):
            self.reset()
            self._target = target
        if self._samples and int(self._samples[-1][0] // SAMPLE_INTERVAL) == int(now // SAMPLE_INTERVAL):
            self._samples.pop()
        self._samples.append((now, temperature))
        while now - self._samples[0][0] > MAX_TREND_HISTORY:
            self._samples.popleft()

        margin = temperature - target
        start, first = self._samples[0]
        if margin <= 0 or margin >= tolerance or now - start < MIN_TREND_HISTORY or not 0 < lead < math.inf:
            return 0.0
        recent_time, recent_temp = next(
            (sample for sample in reversed(self._samples) if now - sample[0] >= RECENT_TREND),
            self._samples[0],
        )
        if self._samples[-2][1] < temperature:
            return 0.0
        cooling_rate = min((first - temperature) / (now - start), (recent_temp - temperature) / (now - recent_time))
        cooling_margin = min(tolerance, cooling_rate * lead)
        if cooling_margin <= margin:
            return 0.0
        fraction = 1.0 - margin / cooling_margin
        return fraction * fraction * (3.0 - 2.0 * fraction)
