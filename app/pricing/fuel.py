"""Fuel for a trip. The driver price includes fuel for the loaded and deadhead miles.

Mileage is a formula, not a model: a tree model cannot extrapolate beyond fuel prices
seen in training, and diesel moved a lot in recent years. Gallon prices are weekly retail
EIA prices per PADD region and ship next to the model.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

FuelKind = Literal["gasoline", "diesel"]
# Fuel kind and loaded miles per gallon for each vehicle class.
ENGINES: dict[str, tuple[FuelKind, float]] = {
    "van": ("gasoline", 16.0),
    "small_straight": ("diesel", 11.0),
    "large_straight": ("diesel", 8.0),
}
NATION = "NUS"  # whole country: states outside a PADD region, and Canada
REGIONS = {
    "R10": "CT ME MA NH RI VT DE DC MD NJ NY PA FL GA NC SC VA WV",
    "R20": "IL IN IA KS KY MI MN MO NE ND SD OH OK TN WI",
    "R30": "AL AR LA MS NM TX",
    "R40": "CO ID MT UT WY",
    "R50": "AK AZ CA HI NV OR WA",
}
REGION_OF = {state: region for region, states in REGIONS.items() for state in states.split()}
# Used when no EIA history was supplied during training. National ballpark; override with
# ``PRICING_FUEL_CSV`` for production accuracy.
FALLBACK_PRICE = {"gasoline": 3.20, "diesel": 3.75}


@dataclass(frozen=True)
class Fill:
    """Fuel for a trip: miles to drive, price per gallon and total cost."""

    miles: float
    per_gallon: float
    cost: float


@dataclass(frozen=True)
class Fuel:
    weeks: list[str]  # week starts ascending, YYYY-MM-DD
    prices: dict[str, dict[str, list[float]]]  # kind -> region -> price per gallon by week

    def write(self, path: Path) -> None:
        path.write_text(
            json.dumps({"weeks": self.weeks, "prices": self.prices}, separators=(",", ":")) + "\n"
        )

    @classmethod
    def read(cls, path: Path) -> Fuel:
        table = json.loads(path.read_text())
        return cls(weeks=table["weeks"], prices=table["prices"])

    @classmethod
    def constant(cls, weeks: list[str], price: dict[str, float] | None = None) -> Fuel:
        """Flat price series for every region: a working default without an EIA download."""
        price = price or FALLBACK_PRICE
        regions = [NATION, *REGIONS]
        return cls(
            weeks=weeks,
            prices={
                kind: {region: [float(price[kind])] * len(weeks) for region in regions}
                for kind in ("gasoline", "diesel")
            },
        )

    @classmethod
    def from_eia_csv(cls, path: Path) -> Fuel:
        """Build from the ``week,kind,region,price`` layout produced by the EIA downloader."""
        import pandas as pd

        table = pd.read_csv(path).pivot(index="week", columns=["kind", "region"], values="price")
        table = table.sort_index().ffill().dropna()
        return cls(
            weeks=[str(week) for week in table.index],
            prices={
                kind: {
                    region: [float(value) for value in table[kind][region]]
                    for region in table[kind].columns
                }
                for kind in ("gasoline", "diesel")
                if kind in table.columns.get_level_values(0)
            },
        )

    def _series(self, kind: str, state: str | None) -> list[float]:
        return self.prices[kind][REGION_OF.get((state or "").upper(), NATION)]

    def _week(self, at: datetime) -> int:
        """Index of ``at`` in the table. After the last known week the last one applies."""
        return max(bisect_right(self.weeks, at.date().isoformat()) - 1, 0)

    def per_gallon(self, kind: str, state: str | None, at: datetime) -> float:
        return self._series(kind, state)[self._week(at)]

    def recent(self, kind: str, state: str | None, at: datetime, count: int) -> tuple[list[str], list[float]]:
        end = self._week(at) + 1
        start = max(end - count, 0)
        return self.weeks[start:end], self._series(kind, state)[start:end]

    def fill(self, klass: str, miles: float, deadhead: float | None, state: str | None, at: datetime) -> Fill:
        """Fuel for loaded plus deadhead miles at the origin region price."""
        kind, miles_per_gallon = ENGINES[klass]
        distance = miles + (deadhead or 0.0)
        per_gallon = self.per_gallon(kind, state, at)
        return Fill(miles=distance, per_gallon=per_gallon, cost=distance / miles_per_gallon * per_gallon)


def weekly_labels(count: int, end: datetime | None = None) -> list[str]:
    """Monday labels for the last ``count`` weeks, ascending."""
    today = (end or datetime.now()).date()
    monday = today - timedelta(days=today.weekday())
    return [(monday - timedelta(weeks=count - 1 - index)).isoformat() for index in range(count)]


def default_fuel(count: int = 156, end: datetime | None = None) -> Fuel:
    return Fuel.constant(weekly_labels(count, end))


__all__ = [
    "ENGINES",
    "FALLBACK_PRICE",
    "NATION",
    "REGIONS",
    "REGION_OF",
    "Fill",
    "Fuel",
    "default_fuel",
    "weekly_labels",
]
