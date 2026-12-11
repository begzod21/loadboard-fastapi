"""Auxiliary tables shipped with the model: postal points, fuel weeks, market zones.

Everything is derived from the company schemas themselves so the model can be retrained
without any external download. Fuel is the exception: EIA history is optional, and a flat
national fallback keeps the pipeline runnable until ``PRICING_FUEL_CSV`` is supplied.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from .extract import table_columns, table_exists, use_schema
from .features import vehicle_class
from .fuel import Fuel, default_fuel
from .geo import AREA, Places, Point, postal_key
from .zones import DAY, Zones, running_by_state

END = ("origin", "destination")
REPOST_HOURS = 24
TRUCKS_HISTORY_DAYS = 400


def _centers(points: pd.DataFrame, key: pd.Series) -> dict[str, Point]:
    """Median coordinates per key: a single geocoder error does not move the point."""
    centers = points.groupby(key)[["lat", "lon"]].median().round(4)
    return {str(name): (float(lat), float(lon)) for name, lat, lon in centers.itertuples()}


def _places_from(points: pd.DataFrame) -> Places:
    points = points[points.lat.between(14, 72) & points.lon.between(-170, -50)]
    postal = points.postal.map(postal_key, na_action="ignore")
    return Places(
        postal=_centers(points, postal),
        area=_centers(points, postal.str[:AREA]),
        state=_centers(points, points.state.str.upper()),
    )


async def _load_points(
    conn: AsyncConnection,
    schema: str,
    since: datetime | None = None,
    limit: int | None = None,
) -> list[dict[str, object]]:
    await use_schema(conn, schema)
    columns = await table_columns(conn, schema, "load_load")
    if not columns:
        return []

    def col(name: str, alias: str, sql_type: str) -> str:
        return f'"{name}" AS {alias}' if name in columns else f"NULL::{sql_type} AS {alias}"

    conditions = ["TRUE"]
    params: dict[str, object] = {}
    if "is_deleted" in columns:
        conditions.append("NOT is_deleted")
    if since is not None and "received_date" in columns:
        conditions.append("received_date >= :since")
        params["since"] = since
    order = "ORDER BY received_date DESC NULLS LAST" if "received_date" in columns else ""
    if limit is not None:
        params["limit"] = int(limit)
    sql = f"""
        SELECT
            {col("pick_up_zip", "origin_zip", "text")},
            {col("pick_up_at_state", "origin_state", "text")},
            {col("pick_up_latitude", "origin_lat", "double precision")},
            {col("pick_up_longitude", "origin_lon", "double precision")},
            {col("deliver_zip", "destination_zip", "text")},
            {col("deliver_to_state", "destination_state", "text")},
            {col("deliver_to_latitude", "destination_lat", "double precision")},
            {col("deliver_to_longitude", "destination_lon", "double precision")}
        FROM load_load
        WHERE {' AND '.join(conditions)}
        {order}
        {"LIMIT :limit" if limit is not None else ""}
    """
    return [dict(row) for row in (await conn.execute(text(sql), params)).mappings()]


async def build_places(
    conn: AsyncConnection,
    schemas: Iterable[str],
    since: datetime | None = None,
    max_loads: int | None = None,
) -> Places:
    frames: list[pd.DataFrame] = []
    for schema in schemas:
        try:
            raw = pd.DataFrame(await _load_points(conn, schema, since=since, limit=max_loads))
            if raw.empty:
                continue
            for end in END:
                frames.append(
                    raw[[f"{end}_zip", f"{end}_state", f"{end}_lat", f"{end}_lon"]].set_axis(
                        ["postal", "state", "lat", "lon"], axis=1
                    )
                )
            if await table_exists(conn, schema, "load_loadpoint"):
                point_columns = await table_columns(conn, schema, "load_loadpoint")
                if {"zip_code", "state", "latitude", "longitude"} <= point_columns:
                    rows = await conn.execute(
                        text(
                            """
                            SELECT
                                zip_code AS postal,
                                state,
                                latitude::double precision AS lat,
                                longitude::double precision AS lon
                            FROM load_loadpoint
                            WHERE zip_code IS NOT NULL AND latitude IS NOT NULL AND longitude IS NOT NULL
                            """
                        )
                    )
                    points = pd.DataFrame([dict(row) for row in rows.mappings()])
                    if not points.empty:
                        points["postal"] = points["postal"].astype(str)
                        frames.append(points)
        except Exception as error:  # noqa: BLE001 - one broken schema must not stop the rest
            await conn.rollback()
            print(f"places: skipping {schema}: {str(error).splitlines()[0]}")
    if not frames:
        return Places(postal={}, area={}, state={})
    points = pd.concat(frames, ignore_index=True)
    points["lat"] = pd.to_numeric(points["lat"], errors="coerce")
    points["lon"] = pd.to_numeric(points["lon"], errors="coerce")
    points["state"] = points["state"].astype("string")
    return _places_from(points.dropna(subset=["lat", "lon"]))


def build_fuel(csv_path: Path | None, end: datetime | None = None) -> Fuel:
    if csv_path is not None and csv_path.exists():
        return Fuel.from_eia_csv(csv_path)
    return default_fuel(end=end)


async def _loads_frame(
    conn: AsyncConnection,
    schema: str,
    since: datetime | None = None,
    limit: int | None = None,
) -> pd.DataFrame:
    await use_schema(conn, schema)
    columns = await table_columns(conn, schema, "load_load")
    if not columns or "received_date" not in columns:
        return pd.DataFrame()

    def col(name: str, sql_type: str) -> str:
        return f'"{name}"' if name in columns else f"NULL::{sql_type}"

    conditions = ["received_date IS NOT NULL"]
    params: dict[str, object] = {}
    if "is_deleted" in columns:
        conditions.append("NOT is_deleted")
    if since is not None:
        conditions.append("received_date >= :since")
        params["since"] = since
    if limit is not None:
        params["limit"] = int(limit)
    sql = f"""
        SELECT
            extract(epoch FROM received_date)::bigint AS posted_ts,
            {col("pick_up_at_state", "text")} AS origin_state,
            {col("deliver_to_state", "text")} AS destination_state,
            {col("pick_up_zip", "text")} AS origin_zip,
            {col("deliver_zip", "text")} AS destination_zip,
            {col("vehicle_type", "text")} AS vehicle_type,
            {col("miles", "double precision")} AS miles
        FROM load_load
        WHERE {' AND '.join(conditions)}
        ORDER BY received_date DESC
        {"LIMIT :limit" if limit is not None else ""}
    """
    frame = pd.DataFrame([dict(row) for row in (await conn.execute(text(sql), params)).mappings()])
    if frame.empty:
        return frame
    frame["klass"] = frame.vehicle_type.map(vehicle_class)
    return frame.dropna(subset=["klass", "origin_state", "destination_state"])


def _dedupe_reposts(feed: pd.DataFrame) -> pd.DataFrame:
    """One row per repost: same route, vehicle and miles within a day of the first appearance."""
    feed = feed.sort_values("posted_ts", kind="stable").reset_index(drop=True)
    key = ["origin_state", "destination_state", "origin_zip", "destination_zip", "vehicle_type", "miles"]
    keyed = feed.dropna(subset=key)
    first = np.full(len(feed), True)
    started: dict[tuple, int] = {}
    window = REPOST_HOURS * 3600
    for index, route, posted in zip(
        keyed.index, keyed[key].itertuples(index=False, name=None), keyed.posted_ts, strict=True
    ):
        start = started.get(route)
        if start is not None and posted - start <= window:
            first[index] = False
        else:
            started[route] = posted
    return feed[first]


async def _vehicle_types(conn: AsyncConnection, schema: str) -> dict[int, str]:
    await use_schema(conn, schema)
    vehicle_columns = await table_columns(conn, schema, "owner_vehicle")
    type_columns = await table_columns(conn, schema, "handbk_vehicletype")
    if not vehicle_columns or "name" not in type_columns:
        return {}
    if "type_id" in vehicle_columns:
        rows = await conn.execute(
            text(
                """
                SELECT v.id, t.name
                FROM owner_vehicle v
                JOIN handbk_vehicletype t ON t.id = v.type_id
                WHERE t.name IS NOT NULL
                """
            )
        )
        return {int(row[0]): str(row[1]) for row in rows}
    if await table_exists(conn, schema, "owner_vehicle_types"):
        rows = await conn.execute(
            text(
                """
                SELECT vt.vehicle_id, t.name
                FROM owner_vehicle_types vt
                JOIN handbk_vehicletype t ON t.id = vt.vehicletype_id
                WHERE t.name IS NOT NULL
                """
            )
        )
        return {int(row[0]): str(row[1]) for row in rows}
    return {}


async def _idle_trucks(conn: AsyncConnection, schema: str, since: datetime) -> pd.DataFrame:
    await use_schema(conn, schema)
    if not await table_exists(conn, schema, "owner_vehiclelocationhistory"):
        return pd.DataFrame()
    columns = await table_columns(conn, schema, "owner_vehiclelocationhistory")
    if not {"vehicle_id", "timestamp", "latitude", "longitude"} <= columns:
        return pd.DataFrame()
    on_order = "bool_or(coalesce(cardinality(orders), 0) > 0)" if "orders" in columns else "false"
    rows = await conn.execute(
        text(
            f"""
            SELECT
                vehicle_id,
                (extract(epoch FROM "timestamp")::bigint / {DAY}) * {DAY} AS day_ts,
                round(avg(latitude)::numeric, 2)::double precision AS lat,
                round(avg(longitude)::numeric, 2)::double precision AS lon,
                {on_order} AS on_order
            FROM owner_vehiclelocationhistory
            WHERE "timestamp" >= :since AND latitude IS NOT NULL AND longitude IS NOT NULL
            GROUP BY vehicle_id, day_ts
            """
        ),
        {"since": since},
    )
    spots = pd.DataFrame([dict(row) for row in rows.mappings()])
    if spots.empty:
        return spots
    types = await _vehicle_types(conn, schema)
    if not types:
        return pd.DataFrame()
    spots["klass"] = spots.vehicle_id.map(types).map(vehicle_class)
    return spots.dropna(subset=["klass"])


def _nearest_states(places: Places, spots: pd.DataFrame) -> pd.Series:
    if not places.state or spots.empty:
        return pd.Series(index=spots.index, dtype=object)
    states = list(places.state)
    coordinates = np.array([places.state[state] for state in states], dtype=float)
    squeeze = math.cos(math.radians(39.0))
    tree = np.column_stack([coordinates[:, 0], coordinates[:, 1] * squeeze])
    lat = spots.lat.to_numpy(dtype=float)
    lon = spots.lon.to_numpy(dtype=float) * squeeze
    nearest = np.empty(len(spots), dtype=int)
    # Chunked so the pairwise distance matrix stays small for a full year of vehicle-days.
    for start in range(0, len(spots), 50_000):
        end = min(start + 50_000, len(spots))
        block = np.column_stack([lat[start:end], lon[start:end]])
        distances = ((block[:, None, :] - tree[None, :, :]) ** 2).sum(axis=2)
        nearest[start:end] = distances.argmin(axis=1)
    return pd.Series(np.array(states, dtype=object)[nearest], index=spots.index)


async def build_zones(
    conn: AsyncConnection,
    schemas: Iterable[str],
    places: Places,
    now: datetime,
    since: datetime | None = None,
    max_loads: int | None = None,
    trucks_days: int = TRUCKS_HISTORY_DAYS,
) -> Zones:
    feed_parts = []
    truck_parts = []
    truck_since = now - timedelta(days=trucks_days)
    for schema in schemas:
        try:
            loads = await _loads_frame(conn, schema, since=since, limit=max_loads)
            if not loads.empty:
                feed_parts.append(loads)
            spots = await _idle_trucks(conn, schema, truck_since)
            if not spots.empty:
                spots = spots[spots.on_order == False].drop_duplicates(  # noqa: E712
                    ["vehicle_id", "day_ts"], keep="last"
                )
                spots = spots[spots.lat.between(24, 50) & spots.lon.between(-125, -66)]
                spots["state"] = _nearest_states(places, spots)
                truck_parts.append(spots.dropna(subset=["state"]))
        except Exception as error:  # noqa: BLE001 - one broken schema must not stop the rest
            await conn.rollback()
            print(f"zones: skipping {schema}: {str(error).splitlines()[0]}")

    if not feed_parts:
        return Zones.empty()

    feed = _dedupe_reposts(pd.concat(feed_parts, ignore_index=True))
    feed["day"] = (feed.posted_ts // DAY).astype(int)
    first_day = int(feed.day.min())
    days = int(feed.day.max()) - first_day + 1
    feed = feed[feed.day >= first_day]

    zones = Zones(
        first_day=first_day,
        days=days,
        loads_out={
            klass: running_by_state(
                rows.rename(columns={"origin_state": "state"})[["state", "day"]], first_day, days
            )
            for klass, rows in feed.groupby("klass")
        },
        loads_in={
            klass: running_by_state(
                rows.rename(columns={"destination_state": "state"})[["state", "day"]], first_day, days
            )
            for klass, rows in feed.groupby("klass")
        },
        idle_trucks={},
    )
    if truck_parts:
        trucks = pd.concat(truck_parts, ignore_index=True)
        trucks["day"] = (trucks.day_ts // DAY).astype(int)
        trucks = trucks[(trucks.day >= first_day) & (trucks.day < first_day + days)]
        zones = Zones(
            first_day=zones.first_day,
            days=zones.days,
            loads_out=zones.loads_out,
            loads_in=zones.loads_in,
            idle_trucks={
                klass: running_by_state(rows[["state", "day"]], first_day, days)
                for klass, rows in trucks.groupby("klass")
            },
        )
    return zones
