"""Request and response models for the price suggestion API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

DriverPriceSource = Literal["entered", "estimated"]
Confidence = Literal["low", "medium", "high"]


class PricePart(BaseModel):
    """One price component in dollars. ``code`` is translated by the client; ``detail`` is shown as-is."""

    code: Literal["driver", "margin", "base", "lane", "urgency", "requirements", "broker", "timing", "company"]
    detail: str | None = None
    amount: float


class PriceLine(BaseModel):
    amount: float
    parts: list[PricePart]


class FuelCost(BaseModel):
    amount: float
    miles: float
    per_gallon: float


class CurvePoint(BaseModel):
    price: float
    chance: float


class Weekly(BaseModel):
    weeks: list[str]
    values: list[float]


class FuelWeekly(Weekly):
    kind: Literal["gasoline", "diesel"]


class Demand(BaseModel):
    state: str
    hours: list[int]


class Zone(BaseModel):
    state: str
    loads_out: float
    loads_in: float
    idle_trucks: float
    rank: int | None
    of: int


class Regime(BaseModel):
    prices: Weekly
    fuel: FuelWeekly
    origin: Demand | None
    destination: Demand | None
    origin_zone: Zone | None
    destination_zone: Zone | None


class PredictIn(BaseModel):
    load_id: int
    # Driver price from the bid form, when the dispatcher already knows it.
    driver_price: float | None = Field(default=None, gt=0, le=100_000)


class PredictOut(BaseModel):
    load_id: int
    model: str
    currency: Literal["USD"] = "USD"
    min: PriceLine
    recommended: PriceLine
    max: PriceLine
    fuel: FuelCost
    market: PriceLine
    driver_price: DriverPriceSource
    confidence: Confidence
    curve: list[CurvePoint]
    regime: Regime | None = None


class ModelInfo(BaseModel):
    loaded: bool
    version: str | None = None
    trained_until: str | None = None


class BatchPrediction(BaseModel):
    tenant: str
    load_id: int
    min: float
    recommended: float
    max: float
    driver_cost: float
    confidence: Confidence
