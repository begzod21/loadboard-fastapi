"""Focused tests for the shared price model: features, tables and response mapping.

The heavy model fit is exercised by ``scripts/train_price_model.py --dry-run`` against
real data; these tests pin the rules that are easy to break silently.
"""

from __future__ import annotations

import datetime
import math

import numpy as np
import pandas as pd

from app.pricing.baseline import fit_baseline, log_baseline
from app.pricing.dataset import broker_wins, clean, decisive_bids
from app.pricing.features import Context, LoadFacts, build, vehicle_class
from app.pricing.fit import market_level, wins_by_broker
from app.pricing.fuel import ENGINES, Fill, default_fuel
from app.pricing.geo import Places
from app.pricing.pricer import Line, Part, Quote
from app.pricing.service import money, response
from app.pricing.zones import Zones

AT = datetime.datetime(2026, 3, 1, 12, tzinfo=datetime.UTC)


def test_vehicle_class_normalizes_case_and_whitespace() -> None:
    assert vehicle_class("  large straight ") == "large_straight"
    assert vehicle_class("Sprinter Van") == "van"
    assert vehicle_class("Reefer") is None
    assert vehicle_class(None) is None


def test_build_rejects_loads_without_miles_or_class() -> None:
    context = Context(at=AT, tenant="acme")
    assert build(LoadFacts(miles=None, vehicle_type="VAN"), context, Zones.empty()) is None
    assert build(LoadFacts(miles=500, vehicle_type="Reefer"), context, Zones.empty()) is None


def test_build_sets_requirement_flags_and_ignores_negations() -> None:
    notes = "Team required. No TSA needed. Liftgate at delivery."
    row = build(
        LoadFacts(
            miles=600,
            vehicle_type="SMALL STRAIGHT",
            origin_state="TX",
            destination_state="GA",
            pickup_raw="ASAP",
            notes=notes,
        ),
        Context(at=AT, tenant="acme"),
        Zones.empty(),
    )
    assert row is not None
    assert row["note_team"] == 1.0
    assert row["note_liftgate"] == 1.0
    assert row["note_twic"] == 0.0
    assert row["pickup_asap"] == 1.0


def test_places_fill_missing_coordinates_by_postal_area_then_state() -> None:
    places = Places(
        postal={"77001": (29.75, -95.36)},
        area={"770": (29.7, -95.3)},
        state={"TX": (31.0, -99.0)},
    )
    exact = places.complete(LoadFacts(miles=100, vehicle_type="VAN", origin_zip="77001-1234"))
    assert exact.origin_lat == 29.75
    area = places.complete(LoadFacts(miles=100, vehicle_type="VAN", origin_zip="77099"))
    assert area.origin_lat == 29.7
    state = places.complete(
        LoadFacts(miles=100, vehicle_type="VAN", origin_zip="00000", origin_state="TX")
    )
    assert state.origin_lat == 31.0


def test_fuel_fill_covers_loaded_and_deadhead_miles() -> None:
    fuel = default_fuel(count=2, end=AT)
    per_gallon = fuel.per_gallon("diesel", "TX", AT)
    fill = fuel.fill("large_straight", miles=100, deadhead=20, state="TX", at=AT)
    assert fill.miles == 120
    assert math.isclose(fill.cost, 120 / ENGINES["large_straight"][1] * per_gallon)


def test_zones_balance_and_ranking() -> None:
    days = 28
    first = 0
    loads_out = {
        "van": {
            "TX": [0, *range(1, days + 1)],
            "GA": [0, *(2 * i for i in range(1, days + 1))],
        }
    }
    idle = {"van": {"TX": [0, *(3 * i for i in range(1, days + 1))], "GA": [0, *(3 * i for i in range(1, days + 1))]}}
    zones = Zones(
        first_day=first,
        days=days,
        loads_out=loads_out,
        loads_in={"van": {"TX": [0] * (days + 1)}},
        idle_trucks={"van": idle["van"]},
    )
    at = datetime.datetime(1970, 1, 29, tzinfo=datetime.UTC)
    assert zones.balance("van", "TX", at) == math.log((28 + 20) / 20)
    ranking = zones.ranking("van", at)
    assert ranking == {"TX": 1, "GA": 2}
    reading = zones.reading("van", "TX", at)
    assert reading is not None
    assert reading.loads_out == 1.0
    assert reading.idle_trucks == 3.0


def _bids() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "tenant": "acme",
                "load_id": 1,
                "bid_ts": 100.0,
                "order_ts": 300.0,
                "order_id": 9,
                "order_status": 1,
                "order_price": 1200.0,
                "bid_price": 1150.0,
                "vehicle_type": "LARGE STRAIGHT",
                "miles": 900,
                "bid_driver_price": 900.0,
                "weight": 30000,
                "notes": "",
                "pickup_ts": 0.0,
                "origin_lat": 32.78,
                "origin_lon": -96.8,
                "destination_lat": 33.75,
                "destination_lon": -84.39,
                "contact_name": "Acme Broker",
            },
            {
                "tenant": "acme",
                "load_id": 1,
                "bid_ts": 200.0,
                "order_ts": 300.0,
                "order_id": 9,
                "order_status": 1,
                "order_price": 1200.0,
                "bid_price": 1200.0,
                "vehicle_type": "LARGE STRAIGHT",
                "miles": 900,
                "bid_driver_price": 900.0,
                "weight": 30000,
                "notes": "",
                "pickup_ts": 0.0,
                "origin_lat": 32.78,
                "origin_lon": -96.8,
                "destination_lat": 33.75,
                "destination_lon": -84.39,
                "contact_name": "Acme Broker",
            },
            {
                "tenant": "acme",
                "load_id": 2,
                "bid_ts": 400.0,
                "order_ts": None,
                "order_id": None,
                "order_status": 7,
                "order_price": None,
                "bid_price": 1200.0,
                "vehicle_type": "LARGE STRAIGHT",
                "miles": 900,
                "bid_driver_price": 900.0,
                "weight": 30000,
                "notes": "",
                "pickup_ts": 0.0,
                "origin_lat": 32.78,
                "origin_lon": -96.8,
                "destination_lat": 33.75,
                "destination_lon": -84.39,
                "contact_name": "Acme Broker",
            },
        ]
    )


def test_decisive_bid_is_the_last_before_the_order() -> None:
    chosen = decisive_bids(_bids())
    assert sorted(chosen.load_id) == [1, 2]
    assert chosen.loc[chosen.load_id == 1].iloc[0].bid_price == 1200.0


def test_clean_drops_rejected_orders() -> None:
    bids = _bids().assign(broker="acme broker", won=lambda f: f.order_id.notna())
    kept = clean(bids)
    assert set(kept.load_id) == {1}  # rejected order removed; both sane bids of load 1 stay


def test_broker_wins_counts_only_earlier_wins() -> None:
    frame = pd.DataFrame(
        {
            "tenant": ["acme", "acme", "acme"],
            "broker": ["acme broker", "acme broker", "acme broker"],
            "bid_ts": [100.0, 200.0, 300.0],
            "order_ts": [150.0, np.nan, 250.0],
            "won": [True, False, True],
        }
    )
    assert broker_wins(frame).tolist() == [0, 1, 2]


def test_wins_by_broker_respects_training_cutoff() -> None:
    wins = pd.DataFrame(
        {"tenant": ["acme", "acme"], "broker": ["b", "b"], "order_ts": [10.0, 30.0]}
    )
    assert wins_by_broker(wins, 20.0) == {"acme": {"b": 1}}


def test_market_level_returns_one_value_per_row_and_latest() -> None:
    frame = pd.DataFrame(
        {
            "vehicle_class": ["van"] * 10,
            "miles": [100.0] * 10,
            "bid_price": [500.0] * 10,
            "bid_ts": [float(i * 86400) for i in range(10)],
        }
    )
    baseline = fit_baseline(frame, np.ones(len(frame)))
    levels, latest = market_level(frame, baseline)
    assert len(levels) == len(frame)
    assert "van" in latest
    assert not math.isnan(latest["van"])
    assert log_baseline(baseline, ["van"], [100.0]).shape == (1,)


def test_money_parses_currency_text() -> None:
    assert money("$1,200.00") == 1200.0
    assert money("1200") == 1200.0
    assert money(None) is None
    assert money("n/a") is None


def test_response_maps_quote_into_api_shape() -> None:
    quote = Quote(
        version="v1",
        min=Line(900.0, [Part("driver", None, 900.0)]),
        recommended=Line(1000.0, [Part("driver", None, 900.0), Part("margin", None, 100.0)]),
        max=Line(1100.0, [Part("driver", None, 900.0), Part("margin", None, 200.0)]),
        fuel=Fill(miles=600.0, per_gallon=3.5, cost=210.0),
        market=Line(950.0, [Part("base", "large straight, 600 mi", 950.0)]),
        confidence="high",
        driver_known=True,
        vehicle_class="large_straight",
        curve=[(900.0, 0.8), (950.0, 0.5)],
        driver_cost=900.0,
    )
    out = response(42, quote, None)
    assert out.load_id == 42
    assert out.model == "v1"
    assert out.driver_price == "entered"
    assert out.recommended.amount == 1000.0
    assert out.fuel.per_gallon == 3.5
    assert out.curve[1].chance == 0.5


def test_places_from_builds_postal_area_and_state_centers() -> None:
    from app.pricing.tables import _places_from

    points = pd.DataFrame(
        [
            {"postal": "07001", "state": "NJ", "lat": 40.0, "lon": -74.0},
            {"postal": "07001", "state": "NJ", "lat": 40.2, "lon": -74.2},
            {"postal": "07002", "state": "NJ", "lat": 40.6, "lon": -74.1},
        ]
    )
    places = _places_from(points)
    assert places.postal["07001"] == (40.1, -74.1)
    assert "070" in places.area
    assert "NJ" in places.state


def test_dedupe_reposts_keeps_one_row_per_day() -> None:
    from app.pricing.tables import _dedupe_reposts

    feed = pd.DataFrame(
        {
            "origin_state": ["TX", "TX", "TX"],
            "destination_state": ["GA", "GA", "GA"],
            "origin_zip": ["75001", "75001", "75001"],
            "destination_zip": ["30301", "30301", "30301"],
            "vehicle_type": ["LARGE STRAIGHT"] * 3,
            "miles": [900, 900, 900],
            "posted_ts": [0, 3_600, 90_000],
        }
    )
    kept = _dedupe_reposts(feed)
    assert kept.posted_ts.tolist() == [0, 90_000]


def test_label_thresholds_can_be_relaxed() -> None:
    from app.pricing.dataset import labeled_from

    january = int(datetime.datetime(2026, 1, 15, tzinfo=datetime.UTC).timestamp())
    february = int(datetime.datetime(2026, 2, 15, tzinfo=datetime.UTC).timestamp())
    frame = pd.DataFrame(
        {
            "tenant": ["dzx"] * 600,
            "bid_ts": [january] * 300 + [february] * 300,
            "won": [True] * 2 + [False] * 298 + [True] * 10 + [False] * 290,
        }
    )
    strict = labeled_from(frame)
    assert datetime.datetime.fromtimestamp(strict["dzx"], datetime.UTC).date() == datetime.date(2026, 2, 1)
    relaxed = labeled_from(frame, min_month_win_rate=0.001)
    assert datetime.datetime.fromtimestamp(relaxed["dzx"], datetime.UTC).date() == datetime.date(2026, 1, 1)


def test_bids_sql_caps_newest_bids() -> None:
    from app.pricing.extract import _bids_sql

    columns = {"id", "load_id", "broker_price", "created_at", "is_deleted"}
    sql = _bids_sql({"id", "miles", "received_date"}, columns, None, since=True, limited=True)
    assert "WITH recent" in sql
    assert "b0.created_at >= :since" in sql
    assert "LIMIT :limit" in sql
    assert "JOIN recent r ON r.id = b.id" in sql

    unlimited = _bids_sql({"id", "miles"}, {"id", "load_id", "broker_price", "created_at"}, None)
    assert ":since" not in unlimited
    assert "LIMIT :limit" not in unlimited
