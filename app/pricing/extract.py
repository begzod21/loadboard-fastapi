"""Read training facts straight from Postgres, one company schema at a time.

Production schemas have a few columns this repository's ORM does not model (ZIP codes on
``load_load``, broker price and creation time on ``load_confirmedload``). The extractor
checks ``information_schema`` first and substitutes ``NULL`` for anything missing, so the
same code works against production and against a fresh database.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# schema_name is interpolated as an identifier; keep it strictly safe, like the tenant layer.
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
LOAD = "load_load"
BID = "load_bid"
ORDER = "load_confirmedload"


def safe_schema(schema: str) -> str:
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"invalid schema name: {schema!r}")
    return schema


def safe_table(table: str) -> str:
    if not _TABLE_RE.fullmatch(table):
        raise ValueError(f"invalid table name: {table!r}")
    return table


async def use_schema(conn: AsyncConnection, schema: str) -> None:
    """Point unqualified table names in later queries at one company schema."""
    await conn.execute(text(f'SET search_path TO "{safe_schema(schema)}", public'))


async def table_columns(conn: AsyncConnection, schema: str, table: str) -> set[str]:
    rows = await conn.execute(
        text(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = :schema AND table_name = :table
            """
        ),
        {"schema": schema, "table": table},
    )
    return {row[0] for row in rows}


async def table_exists(conn: AsyncConnection, schema: str, table: str) -> bool:
    value = await conn.scalar(
        text(
            """
            SELECT 1
            FROM information_schema.tables
            WHERE table_schema = :schema AND table_name = :table
            """
        ),
        {"schema": schema, "table": table},
    )
    return value is not None


async def _company_columns(conn: AsyncConnection, table: str) -> set[str]:
    """Columns of the shared company table, whatever schema it lives in."""
    rows = await conn.execute(
        text("SELECT table_schema FROM information_schema.tables WHERE table_name = :table"),
        {"table": table},
    )
    schemas = {row[0] for row in rows}
    schema = "public" if "public" in schemas else next(iter(schemas), None)
    return await table_columns(conn, schema, table) if schema else set()


async def list_tenants(
    conn: AsyncConnection,
    table: str,
    active_only: bool = True,
    active_status: str = "active",
) -> list[str]:
    """Company schemas from the shared company table, in a stable order.

    ``active_only`` filters on ``status`` when the table has it (case-insensitive),
    otherwise on ``is_active``/``is_deleted``. Pass ``False`` to include every company.
    """
    safe_table(table)
    columns = await _company_columns(conn, table)
    filters = [
        "c.schema_name IS NOT NULL",
        "c.schema_name <> ''",
        "c.schema_name NOT IN ('public', 'information_schema', 'pg_catalog')",
    ]
    params: dict[str, Any] = {}
    if active_only:
        if "status" in columns:
            filters.append("lower(c.status::text) = lower(:active_status)")
            params["active_status"] = active_status
        elif "is_active" in columns:
            filters.append("c.is_active IS TRUE")
        elif "is_deleted" in columns:
            filters.append("c.is_deleted IS NOT TRUE")

    # Only schemas that actually hold a load board: company_company can also list
    # placeholders such as ``public`` that have no load tables.
    rows = await conn.execute(
        text(
            f'SELECT DISTINCT c.schema_name FROM "{table}" c '
            "JOIN information_schema.tables t "
            "  ON t.table_schema = c.schema_name AND t.table_name = 'load_load' "
            f"WHERE {' AND '.join(filters)} ORDER BY c.schema_name"
        ),
        params,
    )
    return [safe_schema(row[0]) for row in rows]


def _optional(columns: set[str], table: str, name: str, sql_type: str) -> str:
    return f'{table}."{name}"' if name in columns else f"NULL::{sql_type}"


def _bids_sql(
    load_columns: set[str],
    bid_columns: set[str],
    order_columns: set[str] | None,
    *,
    since: bool = False,
    limited: bool = False,
) -> str:
    nearby = "nearest_vehicles_count_by_type" if "nearest_vehicles_count_by_type" in load_columns else "nearest_vehicles_count"
    if order_columns is not None:
        order_ts = (
            f'extract(epoch FROM {_optional(order_columns, "c", "created_at", "timestamptz")})::bigint'
        )
        order_price = _optional(order_columns, "c", "broker_price", "numeric")
        order_driver = _optional(order_columns, "c", "driver_price", "numeric")
        order_status = _optional(order_columns, "c", "status", "integer")
        deleted = "AND NOT c.is_deleted" if "is_deleted" in order_columns else ""
        order_join = (
            "LEFT JOIN LATERAL ("
            f"SELECT c.* FROM {ORDER} c WHERE c.load_id = b.load_id {deleted} "
            "ORDER BY c.id LIMIT 1"
            ") c ON true"
        )
        order_id = "c.id"
    else:
        order_ts = "NULL::bigint"
        order_price = order_driver = "NULL::numeric"
        order_status = "NULL::integer"
        order_join = ""
        order_id = "NULL::integer"

    recent_filters = []
    if "is_deleted" in bid_columns:
        recent_filters.append("NOT b0.is_deleted")
    recent_filters.append("b0.created_at IS NOT NULL")
    if since:
        recent_filters.append("b0.created_at >= :since")
    recent_limit = "LIMIT :limit" if limited else ""
    recent = f"""WITH recent AS (
        SELECT b0.id
        FROM {BID} b0
        WHERE {' AND '.join(recent_filters)}
        ORDER BY b0.created_at DESC
        {recent_limit}
    )"""

    return f"""
        {recent}
        SELECT
            b.id AS bid_id,
            b.load_id,
            extract(epoch FROM b.created_at)::bigint AS bid_ts,
            b.broker_price::double precision AS bid_price,
            b.driver_price::double precision AS bid_driver_price,
            {order_id} AS order_id,
            {order_ts} AS order_ts,
            {order_status} AS order_status,
            {order_price}::double precision AS order_price,
            {order_driver}::double precision AS order_driver_price,
            {_optional(load_columns, "l", "vehicle_type", "text")} AS vehicle_type,
            {_optional(load_columns, "l", "suggested_truck", "text")} AS suggested_truck,
            l.miles::double precision AS miles,
            {_optional(load_columns, "l", "miles_out", "double precision")} AS miles_out,
            {_optional(load_columns, "l", nearby, "double precision")} AS nearby_vehicles,
            {_optional(load_columns, "l", "weight", "double precision")} AS weight,
            {_optional(load_columns, "l", "pieces", "double precision")} AS pieces,
            {_optional(load_columns, "l", "pick_up_at_state", "text")} AS origin_state,
            {_optional(load_columns, "l", "deliver_to_state", "text")} AS destination_state,
            {_optional(load_columns, "l", "pick_up_zip", "text")} AS origin_zip,
            {_optional(load_columns, "l", "deliver_zip", "text")} AS destination_zip,
            {_optional(load_columns, "l", "pick_up_latitude", "double precision")} AS origin_lat,
            {_optional(load_columns, "l", "pick_up_longitude", "double precision")} AS origin_lon,
            {_optional(load_columns, "l", "deliver_to_latitude", "double precision")} AS destination_lat,
            {_optional(load_columns, "l", "deliver_to_longitude", "double precision")} AS destination_lon,
            {_optional(load_columns, "l", "contact_name", "text")} AS contact_name,
            {_optional(load_columns, "l", "notes", "text")} AS notes,
            extract(epoch FROM {_optional(load_columns, "l", "received_date", "timestamptz")})::bigint AS posted_ts,
            extract(epoch FROM {_optional(load_columns, "l", "pick_up_date", "timestamptz")})::bigint AS pickup_ts,
            extract(epoch FROM {_optional(load_columns, "l", "delivery_date", "timestamptz")})::bigint AS delivery_ts,
            {_optional(load_columns, "l", "pick_up_date_raw", "text")} AS pickup_raw,
            {_optional(load_columns, "l", "delivery_date_raw", "text")} AS delivery_raw,
            {_optional(load_columns, "l", "posted_amount", "text")} AS posted_amount
        FROM {BID} b
        JOIN recent r ON r.id = b.id
        JOIN {LOAD} l ON l.id = b.load_id
        {order_join}
        WHERE {"NOT b.is_deleted AND " if "is_deleted" in bid_columns else ""}b.created_at IS NOT NULL
        {"" if "is_deleted" not in load_columns else "AND NOT l.is_deleted"}
    """


async def extract_bids(
    conn: AsyncConnection,
    schema: str,
    since: Any | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """One row per non-deleted bid joined with its load and (optionally) its confirmed order.

    ``since`` keeps only newer bids; ``limit`` keeps only the newest N bids for the
    company. Both protect training from scanning years of history on every tenant.
    """
    schema = safe_schema(schema)
    await use_schema(conn, schema)
    load_columns = await table_columns(conn, schema, LOAD)
    bid_columns = await table_columns(conn, schema, BID)
    if not load_columns or not bid_columns:
        raise RuntimeError(f"schema {schema} has no {LOAD}/{BID} tables")
    if not {"id", "load_id", "broker_price", "created_at"} <= bid_columns:
        raise RuntimeError(f"schema {schema}: {BID} is missing required columns")
    if not {"id", "miles"} <= load_columns:
        raise RuntimeError(f"schema {schema}: {LOAD} is missing required columns")

    order_columns = await table_columns(conn, schema, ORDER) or None
    if order_columns is not None and not {"id", "load_id"} <= order_columns:
        order_columns = None

    params: dict[str, Any] = {}
    if since is not None:
        params["since"] = since
    if limit is not None:
        params["limit"] = int(limit)
    sql = _bids_sql(
        load_columns,
        bid_columns,
        order_columns,
        since=since is not None,
        limited=limit is not None,
    )
    rows = await conn.execute(text(sql), params)
    return [{"tenant": schema, **row} for row in rows.mappings()]


async def select_tenants(
    conn: AsyncConnection,
    table: str,
    only: list[str] | None = None,
    active_only: bool = True,
    active_status: str = "active",
) -> list[str]:
    tenants = await list_tenants(conn, table, active_only=active_only, active_status=active_status)
    return [schema for schema in tenants if not only or schema in set(only)]


async def schema_counts(
    conn: AsyncConnection, schema: str, since: Any | None = None
) -> dict[str, int | None]:
    """Bids, loads and orders of one company inside the window, for a pre-training report."""
    schema = safe_schema(schema)
    await use_schema(conn, schema)

    async def count(table: str, date_column: str | None) -> int | None:
        columns = await table_columns(conn, schema, table)
        if not columns:
            return None
        where = []
        params: dict[str, Any] = {}
        if "is_deleted" in columns:
            where.append("NOT is_deleted")
        if since is not None and date_column and date_column in columns:
            where.append(f"{date_column} >= :since")
            params["since"] = since
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        return int(await conn.scalar(text(f"SELECT count(*) FROM {table}{clause}"), params))

    return {
        "bids": await count(BID, "created_at"),
        "loads": await count(LOAD, "received_date"),
        "orders": await count(ORDER, "created_at"),
    }
