"""Three numbers for a load: minimum, recommended and maximum, with their components.

Base: the driver price, which already includes fuel for loaded and deadhead miles. No bid
goes below it.

Before the dispatcher enters a driver price, the numbers come from the corridor brokers
accept bids in (10th, 50th and 90th percentiles of accepted prices), floored by the
estimated driver price.

Once a driver price is entered, the numbers are that price plus margin quantiles.

Recommended is always the middle: the price such loads usually go for. Picking the price
with the best expected margin was measurably worse on held-out wins.

Ported from ``atrek_price_predict``.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np

from .baseline import Baseline, log_price
from .features import (
    CATEGORICAL,
    COLUMNS,
    GROUPS,
    MARGIN_COLUMNS,
    MARKET_COLUMNS,
    REQUIREMENTS,
    WIN_COLUMNS,
    Context,
    LoadFacts,
    Row,
    broker_key,
    build,
)
from .fuel import Fill, Fuel
from .geo import Places
from .trend import Trend
from .zones import Zones

Confidence = Literal["low", "medium", "high"]
MARKET_PARTS = ["base", "lane", "urgency", "requirements", "broker", "timing", "company"]
QUANTILES = {"low": 0.1, "mid": 0.5, "high": 0.9}
MODEL_FILES = ["geo.json", "fuel.json", "trend.json", "zones.json"]
CURVE_STEPS = 31
CURVE_BEYOND = 1.15
ROUND_TO = 5
CLASS_LABELS = {"van": "van", "small_straight": "small straight", "large_straight": "large straight"}


class CannotPrice(ValueError):
    """The load cannot be priced: required facts are missing."""


class IncompatibleModel(ValueError):
    """Model files were trained on a different feature set than this code expects."""


@dataclass(frozen=True)
class Part:
    code: str
    detail: str | None
    amount: float


@dataclass(frozen=True)
class Line:
    amount: float
    parts: list[Part]


@dataclass(frozen=True)
class Quote:
    version: str
    min: Line
    recommended: Line
    max: Line
    fuel: Fill
    market: Line
    confidence: Confidence
    driver_known: bool
    vehicle_class: str
    curve: list[tuple[float, float]]
    driver_cost: float


def _to_step(amount: float) -> float:
    return float(round(amount / ROUND_TO) * ROUND_TO)


def _line(amount: float, parts: list[Part]) -> Line:
    return Line(amount, [part for part in parts if part.amount != 0])


def _details(row: Row) -> dict[str, str]:
    miles = round(math.exp(float(row["log_miles"])))
    details = {"base": f"{CLASS_LABELS[str(row['vehicle_class'])]}, {miles} mi"}
    if "UNKNOWN" not in (row["origin_state"], row["destination_state"]):
        details["lane"] = f"{row['origin_state']} → {row['destination_state']}"
    if row["pickup_asap"]:
        details["urgency"] = "ASAP"
    elif float(row["hours_to_pickup"]) >= 0:
        details["urgency"] = f"pickup in {round(float(row['hours_to_pickup']))} h"
    required = [label for name, (label, _) in REQUIREMENTS.items() if row[name]]
    if required:
        details["requirements"] = ", ".join(required)
    return details


def _pool(rows: list[Row], columns: list[str]):
    from catboost import Pool

    categorical = [index for index, name in enumerate(columns) if name in CATEGORICAL]
    return Pool([[row[name] for name in columns] for row in rows], cat_features=categorical)


@dataclass(frozen=True)
class Pricer:
    version: str
    trained_until: datetime
    baseline: Baseline
    level: dict[str, float]  # current market level over the base curve, per class
    shifts: dict[str, float]  # quantile calibration offsets
    broker_wins: dict[str, dict[str, int]]  # company -> broker -> wins at training time
    price: dict[str, Any]  # accepted price quantiles: low, mid, high
    margin: dict[str, Any]  # margin quantiles above an entered driver price
    driver: Any  # usual driver earnings above fuel on won loads
    win: Any  # chance to win a load at a given price
    places: Places
    fuel: Fuel
    trend: Trend
    zones: Zones

    def save(self, directory: Path, report: dict[str, Any]) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        for name, model in self.price.items():
            model.save_model(str(directory / f"price_{name}.cbm"))
        for name, model in self.margin.items():
            model.save_model(str(directory / f"margin_{name}.cbm"))
        self.driver.save_model(str(directory / "driver.cbm"))
        self.win.save_model(str(directory / "win.cbm"))
        self.places.write(directory / "geo.json")
        self.fuel.write(directory / "fuel.json")
        self.trend.write(directory / "trend.json")
        self.zones.write(directory / "zones.json")
        meta = {
            "version": self.version,
            "trained_until": self.trained_until.isoformat(),
            "columns": COLUMNS,
            "market_columns": MARKET_COLUMNS,
            "margin_columns": MARGIN_COLUMNS,
            "win_columns": WIN_COLUMNS,
            "baseline": self.baseline,
            "level": self.level,
            "shifts": self.shifts,
            "broker_wins": self.broker_wins,
            "report": report,
        }
        (directory / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")

    @classmethod
    def load(cls, directory: Path) -> Pricer:
        from catboost import CatBoostClassifier, CatBoostRegressor

        meta: dict[str, Any] = json.loads((directory / "meta.json").read_text())
        trained_on = [meta.get(key) for key in ("columns", "market_columns", "margin_columns", "win_columns")]
        if trained_on != [COLUMNS, MARKET_COLUMNS, MARGIN_COLUMNS, WIN_COLUMNS]:
            raise IncompatibleModel(f"model {directory} uses a different feature set: retrain it")
        if missing := [name for name in MODEL_FILES if not (directory / name).exists()]:
            raise IncompatibleModel(f"model {directory} is missing {', '.join(missing)}: retrain it")
        return cls(
            version=meta["version"],
            trained_until=datetime.fromisoformat(meta["trained_until"]),
            baseline=meta["baseline"],
            level=meta["level"],
            shifts=meta["shifts"],
            broker_wins=meta["broker_wins"],
            price={
                name: CatBoostRegressor().load_model(str(directory / f"price_{name}.cbm"))
                for name in QUANTILES
            },
            margin={
                name: CatBoostRegressor().load_model(str(directory / f"margin_{name}.cbm"))
                for name in QUANTILES
            },
            driver=CatBoostRegressor().load_model(str(directory / "driver.cbm")),
            win=CatBoostClassifier().load_model(str(directory / "win.cbm")),
            places=Places.read(directory / "geo.json"),
            fuel=Fuel.read(directory / "fuel.json"),
            trend=Trend.read(directory / "trend.json"),
            zones=Zones.read(directory / "zones.json"),
        )

    @classmethod
    def current(cls, models_dir: Path) -> Pricer | None:
        """Model named by the ``current`` file, or None when no model has been trained yet."""
        pointer = models_dir / "current"
        return cls.load(models_dir / pointer.read_text().strip()) if pointer.exists() else None

    def known_wins(self, tenant: str, broker_name: str | None) -> int:
        return self.broker_wins.get(tenant, {}).get(broker_key(broker_name), 0)

    def quote(self, load: LoadFacts, context: Context, driver_price: float | None = None) -> Quote:
        load = self.places.complete(load)
        row = build(load, context, self.zones)
        if row is None or load.miles is None:
            raise CannotPrice("no miles or unknown vehicle class")
        fill = self.fuel.fill(
            str(row["vehicle_class"]), load.miles, load.deadhead_miles, load.origin_state, context.at
        )
        return self.quote_row(row, fill, driver_price)

    def quote_row(self, row: Row, fill: Fill, driver_price: float | None = None) -> Quote:
        klass = str(row["vehicle_class"])
        if klass not in self.baseline:
            raise CannotPrice(f"vehicle class {klass} was not in the training data")
        base = log_price(self.baseline, klass, math.exp(float(row["log_miles"]))) + self.level.get(klass, 0.0)
        pool = _pool([row], MARKET_COLUMNS)
        market = self._market_parts(row, pool, base)
        typical = sum(part.amount for part in market)
        if driver_price is None:
            low = min(typical, self._edge("low", base, pool))
            high = max(typical, self._edge("high", base, pool))
            paid = self.driver.predict(_pool([row], COLUMNS))[0]
            cost = fill.cost + math.exp(base + self.shifts["driver"] + float(paid))
            bottom, middle, top = max(low, cost), max(typical, cost), max(high, cost)
        else:
            cost = driver_price
            asked = _pool([row | {"rel_driver": math.log(driver_price) - base}], MARGIN_COLUMNS)
            margin = {
                name: math.exp(base + self.shifts[f"margin_{name}"] + float(model.predict(asked)[0]))
                for name, model in self.margin.items()
            }
            bottom = cost + min(margin["low"], margin["mid"])
            middle = cost + margin["mid"]
            top = cost + max(margin["high"], margin["mid"])

        # Bids move in five-dollar steps; the minimum rounds up so it never falls under the driver.
        paid = float(round(cost))
        least = max(_to_step(bottom), float(math.ceil(paid / ROUND_TO) * ROUND_TO))
        advised = max(_to_step(middle), least)
        most = max(_to_step(top), advised)
        scale = np.linspace(cost, top * CURVE_BEYOND, CURVE_STEPS)
        bids = [row | {"rel_price": math.log(price) - base} for price in scale]
        chances = self.win.predict_proba(_pool(bids, WIN_COLUMNS))[:, 1]

        def line(amount: float) -> Line:
            return _line(amount, [Part("driver", None, paid), Part("margin", None, amount - paid)])

        usual = float(round(typical))
        whole = [Part(part.code, part.detail, float(round(part.amount))) for part in market]
        whole[0] = Part("base", whole[0].detail, whole[0].amount + usual - sum(part.amount for part in whole))

        width = (top - bottom) / middle
        return Quote(
            version=self.version,
            min=line(least),
            recommended=line(advised),
            max=line(most),
            fuel=Fill(fill.miles, fill.per_gallon, float(round(min(fill.cost, cost)))),
            market=_line(usual, whole),
            vehicle_class=klass,
            curve=[(float(round(price)), float(odds)) for price, odds in zip(scale, chances, strict=True)],
            confidence="high" if width < 0.35 else "medium" if width < 0.6 else "low",
            driver_known=driver_price is not None,
            driver_cost=cost,
        )

    def _edge(self, name: str, base: float, pool: Any) -> float:
        return math.exp(base + self.shifts[name] + float(self.price[name].predict(pool)[0]))

    def _market_parts(self, row: Row, pool: Any, base: float) -> list[Part]:
        """Usual load price (middle accepted price) split into dollar components."""
        shap = self.price["mid"].get_feature_importance(pool, type="ShapValues")[0]
        groups = dict.fromkeys(MARKET_PARTS, 0.0)
        for name, contribution in zip(MARKET_COLUMNS, shap[:-1], strict=True):
            groups[GROUPS[name]] += float(contribution)
        details = _details(row)

        price = math.exp(base + self.shifts["mid"] + float(shap[-1]) + groups.pop("base"))
        parts = [Part("base", details["base"], price)]
        for code, contribution in groups.items():
            following = price * math.exp(contribution)
            parts.append(Part(code, details.get(code), following - price))
            price = following
        return parts
