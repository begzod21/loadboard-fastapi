"""Predict prices for every company schema with the current shared model.

Writes one CSV row per priced load and prints a per-company summary.

Examples:
    python scripts/predict_all_companies.py
    python scripts/predict_all_companies.py --active-only --limit 500 --output /tmp/prices.csv
    python scripts/predict_all_companies.py --schemas dzx,acme --driver-price 900
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.models.load import Load, LoadPoint  # noqa: E402
from app.pricing.extract import list_tenants  # noqa: E402
from app.pricing.pricer import CannotPrice  # noqa: E402
from app.pricing.service import quote_load  # noqa: E402
from app.pricing.store import load_current, model_version  # noqa: E402

# Only the fields the model needs: keeps the scan narrow and avoids PostGIS columns.
LOAD_FIELDS = (
    Load.id,
    Load.miles,
    Load.vehicle_type,
    Load.suggested_truck,
    Load.weight,
    Load.pieces,
    Load.pick_up_at_state,
    Load.deliver_to_state,
    Load.pick_up_latitude,
    Load.pick_up_longitude,
    Load.deliver_to_latitude,
    Load.deliver_to_longitude,
    Load.pick_up_date,
    Load.pick_up_date_raw,
    Load.delivery_date,
    Load.received_date,
    Load.posted_amount,
    Load.contact_name,
    Load.notes,
    Load.miles_out,
    Load.nearest_vehicles_count,
)

COLUMNS = [
    "tenant",
    "load_id",
    "miles",
    "vehicle_class",
    "min",
    "recommended",
    "max",
    "driver_cost",
    "confidence",
    "driver_price",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--schemas", help="comma-separated schema names; default: active companies")
    parser.add_argument("--all-companies", action="store_true", help="ignore the company status filter")
    parser.add_argument("--active-status", default="active", help="value of company_company.status to keep")
    parser.add_argument("--models-dir", help=f"default: {settings.pricing_models_dir}")
    parser.add_argument("--output", default="pricing_predictions.csv", help="CSV output path")
    parser.add_argument("--limit", type=int, default=0, help="max loads per company (0 = all)")
    parser.add_argument("--active-only", action="store_true", help="only active loads")
    parser.add_argument("--driver-price", type=float, default=None, help="use this driver price for every load")
    return parser.parse_args()


async def load_points(session: AsyncSession, ids: list[int]) -> dict[int, list]:
    """Postal codes per load, best effort: not every deployment has load points."""
    if not ids:
        return {}
    from types import SimpleNamespace

    try:
        rows = await session.execute(
            select(LoadPoint.load_id, LoadPoint.order, LoadPoint.zip_code).where(
                LoadPoint.load_id.in_(ids), LoadPoint.zip_code.is_not(None)
            )
        )
    except Exception:  # noqa: BLE001 - points are an accuracy bonus, not a requirement
        await session.rollback()
        return {}
    points: dict[int, list] = {}
    for load_id, order, zip_code in rows:
        points.setdefault(load_id, []).append(SimpleNamespace(order=order, zip_code=zip_code))
    return points


async def predict(args: argparse.Namespace) -> dict:
    models_dir = Path(args.models_dir) if args.models_dir else settings.pricing_models_dir
    pricer = load_current(models_dir)
    if pricer is None:
        raise SystemExit(f"no model in {models_dir}: run scripts/train_price_model.py first")

    engine = create_async_engine(settings.db.async_db_url, pool_pre_ping=True)
    rows: list[dict] = []
    summary: dict[str, dict] = {}
    try:
        async with engine.connect() as conn:
            schemas = await list_tenants(
                conn,
                settings.tenant_table,
                active_only=not args.all_companies and not bool(args.schemas),
                active_status=args.active_status,
            )
        if args.schemas:
            wanted = {name.strip() for name in args.schemas.split(",") if name.strip()}
            schemas = [schema for schema in schemas if schema in wanted]
        if not schemas:
            raise SystemExit("no company schemas matched; try --all-companies or --active-status <value>")

        now = datetime.now(UTC)
        for schema in schemas:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                try:
                    await session.execute(text(f'SET search_path TO "{schema}", public'))
                    stmt = (
                        select(*LOAD_FIELDS)
                        .where(Load.is_deleted.is_(False), Load.miles.is_not(None))
                        .order_by(Load.received_date.desc())
                    )
                    if args.active_only:
                        stmt = stmt.where(Load.is_active.is_(True))
                    if args.limit and args.limit > 0:
                        stmt = stmt.limit(args.limit)
                    loads = (await session.execute(stmt)).all()
                    points = await load_points(session, [load.id for load in loads])
                    priced = 0
                    recommended: list[float] = []
                    for load in loads:
                        try:
                            quote = quote_load(
                                pricer, schema, load, args.driver_price, now, points.get(load.id)
                            )
                        except CannotPrice:
                            continue
                        priced += 1
                        recommended.append(quote.recommended.amount)
                        rows.append(
                            {
                                "tenant": schema,
                                "load_id": load.id,
                                "miles": load.miles,
                                "vehicle_class": quote.vehicle_class,
                                "min": quote.min.amount,
                                "recommended": quote.recommended.amount,
                                "max": quote.max.amount,
                                "driver_cost": round(quote.driver_cost, 2),
                                "confidence": quote.confidence,
                                "driver_price": "entered" if quote.driver_known else "estimated",
                            }
                        )
                    summary[schema] = {
                        "loads": len(loads),
                        "priced": priced,
                        "median_recommended": statistics.median(recommended) if recommended else None,
                    }
                except Exception as error:  # noqa: BLE001 - one broken schema must not stop the rest
                    await session.rollback()
                    summary[schema] = {"loads": 0, "priced": 0, "median_recommended": None, "error": str(error).splitlines()[0][:300]}
    finally:
        await engine.dispose()

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    return {
        "model": model_version(models_dir),
        "output": str(output),
        "companies": len(summary),
        "priced_loads": len(rows),
        "by_company": summary,
    }


def main() -> None:
    print(json.dumps(asyncio.run(predict(parse_args())), indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
