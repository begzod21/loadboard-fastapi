"""Build the training table straight from Postgres: one row per company bid.

Removes rows that do not describe a real deal (probe bids, typos, mileage errors) and
reuses the confirmed order price when it describes the same deal as the bid. Prints what
it dropped and why. Ported from ``atrek_price_predict``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, datetime

import numpy as np
import pandas as pd
from sqlalchemy.ext.asyncio import AsyncConnection

from .baseline import fit_baseline, log_baseline
from .extract import extract_bids
from .features import COLUMNS, Context, LoadFacts, broker_key, build, vehicle_class
from .fuel import Fuel
from .zones import Zones

LOAD = ["tenant", "load_id"]
# Atrek order statuses: vehicle ordered and cancelled (cancellation fee), order rejected.
ORDER_TONU, ORDER_REJECTED = 6, 7
MILES = (20, 3000)
PRICE = (50, 10000)
# A bid further than this from its class curve is a probe or a typo.
OFF_CURVE = (0.4, 2.5)
ROAD_TO_AIR = (0.95, 1.8)
SAME_TOWN_MILES = 30
SAME_TOWN_ROAD_LIMIT = 150
SAME_DEAL = (0.5, 2.0)
DRIVER_SHARE = 0.4
VAN_LIMIT_LB = 5000
STALE_PICKUP_HOURS = 24
MIN_MONTH_WIN_RATE = 0.01
MIN_MONTH_LOADS = 300
MONEY = re.compile(r"[^0-9.\-]")


def moment(epoch: float) -> datetime | None:
    return None if pd.isna(epoch) else datetime.fromtimestamp(float(epoch), UTC)


def number(value: float) -> float | None:
    return None if pd.isna(value) else float(value)


def text(value: object) -> str | None:
    return None if pd.isna(value) else str(value)


def money(value: object) -> float | None:
    """``load_load.posted_amount`` is text such as ``$1,200.00``."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = MONEY.sub("", str(value).replace(",", ""))
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def decisive_bids(bids: pd.DataFrame) -> pd.DataFrame:
    """One bid per load: the last one before the order when won, otherwise the last."""
    bids = bids.sort_values([*LOAD, "bid_ts"])
    before_order = bids.order_ts.isna() | (bids.bid_ts <= bids.order_ts)
    chosen = bids[before_order].groupby(LOAD, sort=False).tail(1)
    rest = bids[~bids.set_index(LOAD).index.isin(chosen.set_index(LOAD).index)]
    return pd.concat([chosen, rest.groupby(LOAD, sort=False).tail(1)], ignore_index=True)


def air_miles(loads: pd.DataFrame) -> pd.Series:
    points = np.radians(
        loads[["origin_lat", "origin_lon", "destination_lat", "destination_lon"]].astype(float)
    )
    half = (
        np.sin((points.destination_lat - points.origin_lat) / 2) ** 2
        + np.cos(points.origin_lat)
        * np.cos(points.destination_lat)
        * np.sin((points.destination_lon - points.origin_lon) / 2) ** 2
    )
    return 3958.8 * 2 * np.arcsin(np.sqrt(half))


def clean(loads: pd.DataFrame) -> pd.DataFrame:
    """Keep bids that describe a real deal. Prints what was removed."""
    klass = loads.vehicle_type.map(vehicle_class)
    sane = klass.notna() & loads.miles.between(*MILES) & loads.bid_price.between(*PRICE)
    curve = fit_baseline(
        pd.DataFrame(
            {"vehicle_class": klass[sane], "miles": loads.miles[sane], "bid_price": loads.bid_price[sane]}
        ),
        np.ones(int(sane.sum())),
    )
    to_curve = pd.Series(np.nan, index=loads.index)
    to_curve[sane] = loads.bid_price[sane] / np.exp(log_baseline(curve, klass[sane], loads.miles[sane]))
    air = air_miles(loads)
    rules = {
        "rejected order: neither a win nor a loss": loads.order_status == ORDER_REJECTED,
        "unknown vehicle class, miles outside 20-3000 or price outside $50-10 000": ~sane,
        "price more than 2.5x off the usual for such miles and vehicle": ~to_curve.between(*OFF_CURVE),
        "miles do not match straight-line distance": (
            (air > SAME_TOWN_MILES) & ~(loads.miles / air).between(*ROAD_TO_AIR)
        )
        | ((air <= SAME_TOWN_MILES) & (loads.miles > SAME_TOWN_ROAD_LIMIT)),
        "pickup more than a day before the bid": loads.pickup_ts < loads.bid_ts - STALE_PICKUP_HOURS * 3600,
        "van with a load above 5000 lb": (klass == "van") & (loads.weight > VAN_LIMIT_LB),
        "load marked as a test": loads.notes.fillna("").str.strip().str.lower() == "test",
    }
    won = loads.order_id.notna()
    dropped = pd.Series(False, index=loads.index)
    print(f"bids before cleaning: {len(loads)}, wins: {int(won.sum())}")
    for reason, bad in rules.items():
        bad = bad & ~dropped
        print(f"  removed {int(bad.sum()):6d}, wins {int((bad & won).sum()):4d}: {reason}")
        dropped |= bad
    return loads[~dropped].reset_index(drop=True)


def labeled_from(
    loads: pd.DataFrame,
    force: bool = False,
    min_month_loads: int = MIN_MONTH_LOADS,
    min_month_win_rate: float = MIN_MONTH_WIN_RATE,
) -> dict[str, float]:
    """For each company, the moment orders start being linked to loads.

    ``force`` is the demo/smoke-test fallback: a tenant with no qualifying month starts
    at its first win, or at its first bid when it has no wins at all.
    """
    month = pd.to_datetime(loads.bid_ts, unit="s").dt.to_period("M")
    stats = loads.groupby(["tenant", month]).won.agg(["mean", "size"])
    good = stats[(stats["mean"] >= min_month_win_rate) & (stats["size"] >= min_month_loads)]
    first = good.reset_index().groupby("tenant").bid_ts.min()
    starts = {tenant: period.start_time.timestamp() for tenant, period in first.items()}
    if force:
        first_win = loads[loads.won].groupby("tenant").bid_ts.min()
        first_bid = loads.groupby("tenant").bid_ts.min()
        for tenant in loads.tenant.unique():
            if tenant not in starts:
                value = first_win.get(tenant, first_bid.get(tenant))
                starts[str(tenant)] = float(value) if value is not None else 0.0
    return starts


def broker_wins(loads: pd.DataFrame) -> np.ndarray:
    """How many loads from this broker the company had already won at bid time."""
    counts = np.zeros(len(loads), dtype=int)
    for _, group in loads[loads.broker != "unknown"].groupby(["tenant", "broker"]):
        if "won" in group:
            won = group[group.won]
            won_at = won.order_ts.fillna(won.bid_ts)
        else:
            won_at = group.order_ts.dropna()
        counted = np.sort(won_at.to_numpy())
        counts[group.index] = np.searchsorted(counted, group.bid_ts.to_numpy(), side="left")
    return counts


def driver_share(driver: pd.Series, price: pd.Series) -> pd.Series:
    """Driver cost where it is believable: below the broker price, but not by a factor."""
    return driver.where((driver >= DRIVER_SHARE * price) & (driver < price))


async def read_bids(
    conn: AsyncConnection,
    schemas: Iterable[str],
    since: object | None = None,
    max_bids: int | None = None,
) -> pd.DataFrame:
    """Concat the bid facts of every company schema, skipping schemas that cannot be read.

    ``since`` and ``max_bids`` are passed to the extractor: only newer bids and at most
    ``max_bids`` newest bids per company.
    """
    frames: list[pd.DataFrame] = []
    for schema in schemas:
        try:
            frame = pd.DataFrame(await extract_bids(conn, schema, since=since, limit=max_bids))
        except Exception as error:  # noqa: BLE001 - one broken schema must not stop the rest
            await conn.rollback()
            print(f"skipping {schema}: {str(error).splitlines()[0]}")
            continue
        if not frame.empty:
            frames.append(frame)
    if not frames:
        raise RuntimeError("no bids found in any company schema")
    return pd.concat(frames, ignore_index=True)


def prepare(
    bids: pd.DataFrame,
    force_labels: bool = False,
    min_month_loads: int = MIN_MONTH_LOADS,
    min_month_win_rate: float = MIN_MONTH_WIN_RATE,
) -> pd.DataFrame:
    """Clean raw bids into one row per load with win/label information."""
    bids = bids.copy()
    # asyncpg returns SQL NULL as None, which pandas keeps in object columns; make them numeric.
    for name in (
        "bid_ts",
        "order_ts",
        "posted_ts",
        "pickup_ts",
        "delivery_ts",
        "miles",
        "bid_price",
        "bid_driver_price",
        "order_price",
        "order_driver_price",
        "weight",
        "pieces",
        "miles_out",
        "nearby_vehicles",
        "order_status",
    ):
        if name in bids:
            bids[name] = pd.to_numeric(bids[name], errors="coerce")
    # The card often has no vehicle type; the broker's wish is the next best signal.
    bids["vehicle_type"] = bids.vehicle_type.fillna(bids.suggested_truck)
    loads = clean(decisive_bids(bids))
    loads["won"] = loads.order_id.notna()
    starts = labeled_from(
        loads,
        force=force_labels,
        min_month_loads=min_month_loads,
        min_month_win_rate=min_month_win_rate,
    )
    loads["labeled"] = loads.bid_ts >= loads.tenant.map(starts).fillna(np.inf)
    loads["broker"] = loads.contact_name.map(broker_key)
    loads["broker_wins"] = broker_wins(loads)
    return loads


def build_dataset(loads: pd.DataFrame, fuel: Fuel, zones: Zones) -> pd.DataFrame:
    """Feature rows plus the fuel and price columns the fit step needs."""
    rows, fills = [], []
    kept: list[int] = []
    for position, load in enumerate(loads.itertuples(index=False)):
        at = datetime.fromtimestamp(float(load.bid_ts), UTC)
        row = build(
            LoadFacts(
                miles=number(load.miles),
                vehicle_type=text(load.vehicle_type),
                weight_lb=number(load.weight),
                pieces=number(load.pieces),
                origin_state=text(load.origin_state),
                destination_state=text(load.destination_state),
                origin_zip=text(load.origin_zip),
                destination_zip=text(load.destination_zip),
                origin_lat=number(load.origin_lat),
                origin_lon=number(load.origin_lon),
                destination_lat=number(load.destination_lat),
                destination_lon=number(load.destination_lon),
                pickup_at=moment(load.pickup_ts),
                pickup_raw=text(load.pickup_raw),
                deliver_at=moment(load.delivery_ts),
                posted_at=moment(load.posted_ts),
                posted_amount=money(load.posted_amount),
                broker_name=text(load.contact_name),
                notes=text(load.notes),
                deadhead_miles=number(load.miles_out),
                nearby_vehicles=number(load.nearby_vehicles),
            ),
            Context(at=at, tenant=str(load.tenant), broker_wins=int(load.broker_wins)),
            zones,
        )
        if row is None:
            continue
        rows.append(row)
        kept.append(int(loads.index[position]))
        fills.append(
            fuel.fill(
                str(row["vehicle_class"]), load.miles, number(load.miles_out), text(load.origin_state), at
            )
        )
    if not rows:
        raise RuntimeError("no load could be described by the feature builder")

    kept_loads = loads.loc[kept]
    features = pd.DataFrame(rows, columns=COLUMNS, index=kept)
    features["fuel_miles"] = [fill.miles for fill in fills]
    features["fuel_per_gallon"] = [fill.per_gallon for fill in fills]
    features["fuel_cost"] = [fill.cost for fill in fills]

    # The order describes the same deal when it was not cancelled and the price is close.
    same_deal = (kept_loads.order_status != ORDER_TONU) & (
        kept_loads.order_price / kept_loads.bid_price
    ).between(*SAME_DEAL)
    final_price = kept_loads.order_price.where(same_deal, kept_loads.bid_price).where(kept_loads.won)
    bid_driver = driver_share(kept_loads.bid_driver_price, kept_loads.bid_price)
    dataset = pd.concat(
        [
            kept_loads[["load_id", "bid_ts", "order_ts", "won", "labeled", "miles", "bid_price"]],
            pd.DataFrame(
                {
                    "final_price": final_price,
                    "driver_price": driver_share(kept_loads.order_driver_price, final_price)
                    .where(same_deal)
                    .fillna(bid_driver),
                    "bid_driver_price": bid_driver,
                },
                index=kept,
            ),
            features,
        ],
        axis=1,
    )
    return dataset.reset_index(drop=True)


async def load_training_frame(
    conn: AsyncConnection,
    schemas: Iterable[str],
    fuel: Fuel,
    zones: Zones,
    force_labels: bool = False,
    min_month_loads: int = MIN_MONTH_LOADS,
    min_month_win_rate: float = MIN_MONTH_WIN_RATE,
    since: object | None = None,
    max_bids: int | None = None,
) -> pd.DataFrame:
    bids = await read_bids(conn, schemas, since=since, max_bids=max_bids)
    return build_dataset(
        prepare(
            bids,
            force_labels=force_labels,
            min_month_loads=min_month_loads,
            min_month_win_rate=min_month_win_rate,
        ),
        fuel,
        zones,
    )


def summarize(dataset: pd.DataFrame) -> str:
    labeled = dataset[dataset.labeled]
    summary = labeled.groupby("tenant").agg(loads=("won", "size"), wins=("won", "sum"), rate=("won", "mean"))
    return summary.round(4).to_string()
