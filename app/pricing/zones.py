"""Zones: how many loads leave and enter a state, and how many trucks sit idle there.

Good places are where loads always appear. Counts come from the whole load board, not
from company bids, and from vehicle positions of companies working in the system. The
load balance for the four weeks before a bid is a model feature; idle trucks are shown
to the dispatcher only because they added nothing on top of the balance.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

DAY = 86400
WINDOW_DAYS = 28
# A balance built from a handful of loads in a quiet state means nothing: pull it to even.
SMOOTH = 20
# A state is ranked when at least this many idle trucks sit there per day.
RANKED_FROM_TRUCKS = 3.0


@dataclass(frozen=True)
class Reading:
    """Zone over four weeks, averaged per day."""

    loads_out: float
    loads_in: float
    idle_trucks: float


@dataclass(frozen=True)
class Zones:
    first_day: int  # first day of the table, days since 1970-01-01 UTC
    days: int
    # Running totals per day; each series starts with zero so a window sum is a subtraction.
    loads_out: dict[str, dict[str, list[int]]]  # class -> state -> loads out
    loads_in: dict[str, dict[str, list[int]]]  # class -> state -> loads in
    idle_trucks: dict[str, dict[str, list[int]]]  # class -> state -> idle truck-days

    def write(self, path: Path) -> None:
        tables = {
            "first_day": self.first_day,
            "days": self.days,
            "loads_out": self.loads_out,
            "loads_in": self.loads_in,
            "idle_trucks": self.idle_trucks,
        }
        path.write_text(json.dumps(tables, separators=(",", ":")) + "\n")

    @classmethod
    def read(cls, path: Path) -> Zones:
        return cls(**json.loads(path.read_text()))

    @classmethod
    def empty(cls) -> Zones:
        return cls(first_day=0, days=0, loads_out={}, loads_in={}, idle_trucks={})

    def _window(self, at: datetime) -> tuple[int, int] | None:
        """Four weeks before the day of ``at``; after the table ends the last weeks apply."""
        end = min(int(at.timestamp() // DAY) - self.first_day, self.days)
        return (end - WINDOW_DAYS, end) if end >= WINDOW_DAYS else None

    def reading(self, klass: str, state: str | None, at: datetime) -> Reading | None:
        window = self._window(at)
        out = self.loads_out.get(klass, {}).get((state or "").upper())
        if window is None or out is None:
            return None
        start, end = window
        into = self.loads_in.get(klass, {}).get((state or "").upper())
        idle = self.idle_trucks.get(klass, {}).get((state or "").upper())
        return Reading(
            loads_out=(out[end] - out[start]) / WINDOW_DAYS,
            loads_in=(into[end] - into[start]) / WINDOW_DAYS if into else 0.0,
            idle_trucks=(idle[end] - idle[start]) / WINDOW_DAYS if idle else 0.0,
        )

    def balance(self, klass: str, state: str | None, at: datetime) -> float | None:
        """Log ratio of loads out to loads in. Below zero: leaving is harder than entering."""
        reading = self.reading(klass, state, at)
        if reading is None:
            return None
        return math.log(
            (reading.loads_out * WINDOW_DAYS + SMOOTH) / (reading.loads_in * WINDOW_DAYS + SMOOTH)
        )

    def ranking(self, klass: str, at: datetime) -> dict[str, int]:
        """States by loads per idle truck: first place is the deadest state."""
        scores = {}
        for state in self.loads_out.get(klass, {}):
            reading = self.reading(klass, state, at)
            if reading is not None and reading.idle_trucks >= RANKED_FROM_TRUCKS:
                scores[state] = reading.loads_out / reading.idle_trucks
        return {state: place for place, state in enumerate(sorted(scores, key=scores.__getitem__), start=1)}


def running_by_state(frame, first_day: int, days: int) -> dict[str, list[int]]:
    """Daily cumulative load counts per state. ``frame`` needs ``day`` and ``state`` columns."""
    table = frame.groupby(["state", "day"]).size().unstack("state", fill_value=0)
    table = table.reindex(range(first_day, first_day + days), fill_value=0)
    return {state: [0, *(int(total) for total in table[state].cumsum())] for state in table.columns}


def running_counts(frame, first_day: int, days: int) -> list[int]:
    """Daily cumulative count of a single series (idle trucks)."""
    table = frame.groupby("day").size().reindex(range(first_day, first_day + days), fill_value=0)
    return [0, *(int(total) for total in table.cumsum())]
