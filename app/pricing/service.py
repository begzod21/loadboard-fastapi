"""Build a live quote for one load of the current company schema."""

from __future__ import annotations

import datetime
import re
from dataclasses import asdict
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .features import Context, LoadFacts, vehicle_class
from .fuel import ENGINES
from .pricer import Pricer, Quote
from .schemas import (
    CurvePoint,
    Demand,
    FuelCost,
    FuelWeekly,
    PredictOut,
    PriceLine,
    Regime,
    Weekly,
    Zone,
)

if TYPE_CHECKING:  # pragma: no cover - imports pull in app settings and a live database
    from ..models.load import Load, LoadPoint

REGIME_WEEKS = 8
DEMAND_HOURS = 24
MONEY = re.compile(r"[^0-9.\-]")


def money(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        number = float(value)
        return number if number > 0 else None
    cleaned = MONEY.sub("", str(value).replace(",", ""))
    try:
        number = float(cleaned) if cleaned else None
    except ValueError:
        return None
    return number if number and number > 0 else None


def _float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _postal_codes(points: list[LoadPoint]) -> tuple[str | None, str | None]:
    ordered = sorted(points, key=lambda point: (point.order is None, point.order or 0))
    codes = [point.zip_code for point in ordered if point.zip_code]
    if not codes:
        return None, None
    if len(codes) == 1:
        return codes[0], None
    return codes[0], codes[-1]


def load_facts(load: Load, points: list[LoadPoint] | None = None) -> LoadFacts:
    origin_zip, destination_zip = _postal_codes(points or [])
    return LoadFacts(
        miles=_float(load.miles),
        vehicle_type=load.vehicle_type or load.suggested_truck,
        weight_lb=_float(load.weight),
        pieces=_float(load.pieces),
        origin_state=load.pick_up_at_state,
        destination_state=load.deliver_to_state,
        origin_zip=origin_zip,
        destination_zip=destination_zip,
        origin_lat=_float(load.pick_up_latitude),
        origin_lon=_float(load.pick_up_longitude),
        destination_lat=_float(load.deliver_to_latitude),
        destination_lon=_float(load.deliver_to_longitude),
        pickup_at=load.pick_up_date,
        pickup_raw=load.pick_up_date_raw,
        deliver_at=load.delivery_date,
        posted_at=load.received_date,
        posted_amount=money(load.posted_amount),
        broker_name=load.contact_name,
        notes=load.notes,
        deadhead_miles=_float(load.miles_out),
        nearby_vehicles=_float(load.nearest_vehicles_count),
    )


def quote_load(
    pricer: Pricer,
    tenant: str,
    load: Load,
    driver_price: float | None,
    now: datetime.datetime,
    points: list[LoadPoint] | None = None,
) -> Quote:
    facts = load_facts(load, points)
    context = Context(at=now, tenant=tenant, broker_wins=pricer.known_wins(tenant, load.contact_name))
    return pricer.quote(facts, context, driver_price)


async def demand(
    session: AsyncSession, state: str | None, klass: str, now: datetime.datetime
) -> Demand | None:
    """Loads of the same class posted from a state in the last day, bucketed by hour."""
    if not state:
        return None
    from ..models.load import Load

    rows = await session.execute(
        select(Load.received_date, Load.vehicle_type, Load.suggested_truck).where(
            Load.pick_up_at_state == state,
            Load.received_date >= now - datetime.timedelta(hours=DEMAND_HOURS),
            Load.is_deleted.is_(False),
        )
    )
    hours = [0] * DEMAND_HOURS
    for posted_at, vehicle_type, suggested_truck in rows:
        if posted_at is None or vehicle_class(vehicle_type or suggested_truck) != klass:
            continue
        age = int((now - posted_at).total_seconds() // 3600)
        if 0 <= age < DEMAND_HOURS:
            hours[-1 - age] += 1
    return Demand(state=state.upper(), hours=hours)


def zone(
    pricer: Pricer, state: str | None, klass: str, ranking: dict[str, int], now: datetime.datetime
) -> Zone | None:
    reading = pricer.zones.reading(klass, state, now)
    if reading is None or not state:
        return None
    return Zone(
        state=state.upper(),
        loads_out=round(reading.loads_out, 1),
        loads_in=round(reading.loads_in, 1),
        idle_trucks=round(reading.idle_trucks, 1),
        rank=ranking.get(state.upper()),
        of=len(ranking),
    )


async def regime(
    session: AsyncSession, pricer: Pricer, load: Load, quote: Quote, now: datetime.datetime
) -> Regime | None:
    """What is happening around the load: class prices, fuel, load flow and zones."""
    klass = quote.vehicle_class
    engine = ENGINES.get(klass)
    if engine is None:
        return None
    kind = engine[0]
    weeks, per_gallon = pricer.fuel.recent(kind, load.pick_up_at_state, now, REGIME_WEEKS)
    trend_weeks = pricer.trend.weeks[-REGIME_WEEKS:]
    trend_values = pricer.trend.levels.get(klass, [])[-REGIME_WEEKS:]
    if len(trend_weeks) != len(trend_values):
        trend_weeks, trend_values = [], []
    ranking = pricer.zones.ranking(klass, now)
    return Regime(
        prices=Weekly(weeks=trend_weeks, values=[float(value) for value in trend_values]),
        fuel=FuelWeekly(kind=kind, weeks=weeks, values=per_gallon),
        origin=await demand(session, load.pick_up_at_state, klass, now),
        destination=await demand(session, load.deliver_to_state, klass, now),
        origin_zone=zone(pricer, load.pick_up_at_state, klass, ranking, now),
        destination_zone=zone(pricer, load.deliver_to_state, klass, ranking, now),
    )


def response(load_id: int, quote: Quote, regime_out: Regime | None) -> PredictOut:
    return PredictOut(
        load_id=load_id,
        model=quote.version,
        min=PriceLine.model_validate(asdict(quote.min)),
        recommended=PriceLine.model_validate(asdict(quote.recommended)),
        max=PriceLine.model_validate(asdict(quote.max)),
        fuel=FuelCost(
            amount=quote.fuel.cost,
            miles=round(quote.fuel.miles),
            per_gallon=round(quote.fuel.per_gallon, 2),
        ),
        market=PriceLine.model_validate(asdict(quote.market)),
        driver_price="entered" if quote.driver_known else "estimated",
        confidence=quote.confidence,
        curve=[CurvePoint(price=price, chance=chance) for price, chance in quote.curve],
        regime=regime_out,
    )
