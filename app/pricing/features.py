"""Load features shared by training and serving.

The same code builds a row in the training dataset and a row for a live quote, so the
model never sees features encoded differently in the two paths. Ported from the
``atrek_price_predict`` project.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .zones import Zones

VEHICLE_CLASSES = {
    "CARGO VAN": "van",
    "SPRINTER": "van",
    "SPRINTER VAN": "van",
    "VAN": "van",
    "SMALL STRAIGHT": "small_straight",
    "LARGE STRAIGHT": "large_straight",
}

# Feature -> price component it contributes to. Insertion order is the model column order.
GROUPS: dict[str, str] = {
    "log_miles": "base",
    "vehicle_class": "base",
    "origin_lat": "lane",
    "origin_lon": "lane",
    "destination_lat": "lane",
    "destination_lon": "lane",
    "origin_state": "lane",
    "destination_state": "lane",
    "zone_balance_origin": "lane",
    "zone_balance_destination": "lane",
    "hours_to_pickup": "urgency",
    "pickup_asap": "urgency",
    "window_hours": "urgency",
    "required_mph": "urgency",
    "note_urgent": "urgency",
    "weight_lb": "requirements",
    "pieces": "requirements",
    "note_team": "requirements",
    "note_liftgate": "requirements",
    "note_assist": "requirements",
    "note_hazmat": "requirements",
    "note_dock_high": "requirements",
    "note_twic": "requirements",
    "broker": "broker",
    "broker_wins": "broker",
    "posted_per_mile": "broker",
    "posted_minutes_ago": "timing",
    "local_hour": "timing",
    "weekday": "timing",
    "deadhead_miles": "fleet",
    "nearby_vehicles": "fleet",
    "tenant": "company",
}
COLUMNS = list(GROUPS)
CATEGORICAL = ["vehicle_class", "origin_state", "destination_state", "broker", "tenant"]
# Values that change while a load sits on the board. They are only seen by the driver-pay
# and win models so that the shown price does not jump between two openings of one load.
DRIVER_ONLY = ["posted_minutes_ago", "deadhead_miles", "nearby_vehicles"]
MARKET_COLUMNS = [name for name in COLUMNS if name not in DRIVER_ONLY]
# Margin models see the entered driver price, expressed as log(driver / base price).
MARGIN_COLUMNS = [*MARKET_COLUMNS, "rel_driver"]
# The win model does not see the company: how fast the chance falls with price is decided
# by the broker, and per-company data makes the model believe price barely matters.
WIN_COLUMNS = [*(name for name in COLUMNS if name != "tenant"), "rel_price"]

# Requirements found in load notes: the label shown to the dispatcher and the matcher.
REQUIREMENTS = {
    "note_team": ("team", re.compile(r"\bteam\b", re.I)),
    "note_liftgate": ("liftgate", re.compile(r"lift\s*-?gate|\blg\b", re.I)),
    "note_assist": (
        "driver assist",
        re.compile(r"driver\s*assist|hand\s*(un)?load|pallet\s*jack|\bpj\b|inside\s*deliver", re.I),
    ),
    "note_hazmat": ("hazmat", re.compile(r"haz", re.I)),
    "note_dock_high": ("dock high", re.compile(r"dock\s*high", re.I)),
    "note_twic": ("TWIC/TSA", re.compile(r"\btwic\b|\btsa\b", re.I)),
}
# Negated requirements are removed before matching: "No TSA needed", "TWIC not required".
NEGATED = {
    "note_twic": re.compile(
        r"\b(?:no|non|without)\s+(?:twic|tsa)\b(?:\s*(?:or|and|/|-)\s*(?:twic|tsa)\b)?"
        r"|\bnot\s+(?:twic|tsa)\b"
        r"|\b(?:twic|tsa)\b(?:\s*(?:or|and|/|-)\s*(?:twic|tsa)\b)?\s*(?:cards?\s*)?(?:is\s*|are\s*)?"
        r"(?:not|n/a)\b",
        re.I,
    ),
}
URGENT = re.compile(r"asap|ready\s*now|\bhot\b|urgent|rush|\bdirect\b|expedit|critical|must\s*deliver", re.I)
ASAP = re.compile(r"asap|ready\s*now|immediate", re.I)
NOT_WORD = re.compile(r"[^a-z0-9]+")
NAN = math.nan

Row = dict[str, float | str]


@dataclass(frozen=True)
class LoadFacts:
    """Everything known about a load when a bid is placed. Site independent."""

    miles: float | None
    vehicle_type: str | None
    weight_lb: float | None = None
    pieces: float | None = None
    origin_state: str | None = None
    destination_state: str | None = None
    origin_zip: str | None = None
    destination_zip: str | None = None
    origin_lat: float | None = None
    origin_lon: float | None = None
    destination_lat: float | None = None
    destination_lon: float | None = None
    pickup_at: datetime | None = None
    pickup_raw: str | None = None
    deliver_at: datetime | None = None
    posted_at: datetime | None = None
    posted_amount: float | None = None
    broker_name: str | None = None
    notes: str | None = None
    deadhead_miles: float | None = None
    nearby_vehicles: float | None = None


@dataclass(frozen=True)
class Context:
    at: datetime  # quote/bid moment, timezone aware
    tenant: str  # company key (schema name)
    broker_wins: int = 0  # loads from this broker the company has already won


def text_value(value: object) -> str | None:
    """A real string, never pandas NaN or another type that leaked through the frame."""
    return value if isinstance(value, str) else None


def vehicle_class(vehicle_type: object) -> str | None:
    name = text_value(vehicle_type)
    return VEHICLE_CLASSES.get(name.strip().upper()) if name else None


def broker_key(name: object) -> str:
    """Broker name without case or punctuation, so one name does not split into variants."""
    text = text_value(name)
    return NOT_WORD.sub(" ", text.lower()).strip() or "unknown" if text else "unknown"


def _hours(later: datetime | None, earlier: datetime | None) -> float:
    if later is None or earlier is None:
        return NAN
    return (later - earlier).total_seconds() / 3600


def _clamp(value: float, low: float, high: float) -> float:
    return value if math.isnan(value) else min(max(value, low), high)


def _finite(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) or math.isinf(number) else number


def _number(value: object) -> float:
    number = _finite(value)
    return NAN if number is None else number


def build(load: LoadFacts, context: Context, zones: Zones) -> Row | None:
    """Feature row, or None when the load cannot be priced (no miles or unknown class)."""
    klass = vehicle_class(load.vehicle_type)
    miles = _finite(load.miles)
    if klass is None or miles is None or miles <= 0:
        return None

    pickup_raw = text_value(load.pickup_raw)
    asap = bool(ASAP.search(pickup_raw or ""))
    window = _hours(load.deliver_at, load.pickup_at or (context.at if asap else None))
    # Local time is estimated from origin longitude: 15 degrees per hour.
    origin_lon = _finite(load.origin_lon)
    local = context.at + timedelta(hours=round((origin_lon if origin_lon is not None else -90.0) / 15))
    # Training clips notes to 500 chars; do the same here.
    notes = (text_value(load.notes) or "")[:500]
    posted_number = _finite(load.posted_amount)
    posted = posted_number if posted_number and posted_number > 0 else None

    origin_state = (text_value(load.origin_state) or "unknown").upper()
    destination_state = (text_value(load.destination_state) or "unknown").upper()
    row: Row = {
        "log_miles": math.log(miles),
        "vehicle_class": klass,
        "origin_lat": _number(load.origin_lat),
        "origin_lon": _number(load.origin_lon),
        "destination_lat": _number(load.destination_lat),
        "destination_lon": _number(load.destination_lon),
        "origin_state": origin_state,
        "destination_state": destination_state,
        "zone_balance_origin": _number(zones.balance(klass, origin_state, context.at)),
        "zone_balance_destination": _number(zones.balance(klass, destination_state, context.at)),
        "hours_to_pickup": _clamp(_hours(load.pickup_at, context.at), -24.0, 240.0),
        "pickup_asap": float(asap),
        "window_hours": window if window > 0 else NAN,
        "required_mph": min(miles / window, 120.0) if window > 0.5 else NAN,
        "note_urgent": float(bool(URGENT.search(notes))),
        "weight_lb": _number(load.weight_lb),
        "pieces": _number(load.pieces),
        "broker": broker_key(load.broker_name),
        "broker_wins": float(min(context.broker_wins, 50)),
        "posted_per_mile": posted / miles if posted is not None else NAN,
        "posted_minutes_ago": _clamp(_hours(context.at, load.posted_at) * 60, 0.0, 1440.0),
        "local_hour": local.hour + local.minute / 60,
        "weekday": float(local.weekday()),
        "deadhead_miles": _number(load.deadhead_miles),
        "nearby_vehicles": _number(load.nearby_vehicles),
        "tenant": context.tenant,
    }
    for name, (_, pattern) in REQUIREMENTS.items():
        negated = NEGATED.get(name)
        row[name] = float(bool(pattern.search(negated.sub(" ", notes) if negated else notes)))
    return row
