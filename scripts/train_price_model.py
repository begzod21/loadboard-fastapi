"""Train one shared price model on every company schema in Postgres.

Examples:
    python scripts/train_price_model.py
    python scripts/train_price_model.py --dry-run
    python scripts/train_price_model.py --schemas dzx,acme --report train_report.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.pricing.extract import list_tenants  # noqa: E402
from app.pricing.fit import train_model, write_report  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--schemas", help="comma-separated schema names; default: every company")
    parser.add_argument("--models-dir", help=f"default: {settings.pricing_models_dir}")
    parser.add_argument("--fuel-csv", help="EIA weekly fuel CSV (week,kind,region,price)")
    parser.add_argument("--holdout-days", type=int, default=75, help="holdout window for the sanity check")
    parser.add_argument("--min-wins", type=int, default=50, help="minimum labeled wins to train")
    parser.add_argument(
        "--min-month-loads", type=int, default=300, help="bids a company-month needs to be labeled"
    )
    parser.add_argument(
        "--min-month-win-rate", type=float, default=0.01, help="win rate a company-month needs to be labeled"
    )
    parser.add_argument("--dry-run", action="store_true", help="holdout check only, save nothing")
    parser.add_argument(
        "--allow-small",
        action="store_true",
        help="demo/smoke run: label every company, skip holdout, need one win",
    )
    parser.add_argument("--report", help="also write the JSON report to this file")
    return parser.parse_args()


async def run(args: argparse.Namespace) -> dict:
    engine = create_async_engine(settings.db.async_db_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            schemas = await list_tenants(conn, settings.tenant_table)
        if args.schemas:
            wanted = {name.strip() for name in args.schemas.split(",") if name.strip()}
            schemas = [schema for schema in schemas if schema in wanted]
        if not schemas:
            raise SystemExit("no company schemas matched")

        models_dir = Path(args.models_dir) if args.models_dir else settings.pricing_models_dir
        fuel_csv = Path(args.fuel_csv) if args.fuel_csv else (
            Path(settings.PRICING_FUEL_CSV) if settings.PRICING_FUEL_CSV else None
        )
        print(f"training on {len(schemas)} schemas: {', '.join(schemas)}")
        report = await train_model(
            engine,
            schemas,
            models_dir,
            fuel_csv=fuel_csv,
            dry_run=args.dry_run,
            holdout_days=args.holdout_days,
            allow_small=args.allow_small,
            min_wins=args.min_wins,
            min_month_loads=args.min_month_loads,
            min_month_win_rate=args.min_month_win_rate,
        )
    finally:
        await engine.dispose()

    report["finished_at"] = datetime.now(UTC).isoformat()
    if args.report:
        write_report(report, Path(args.report))
    return report


def main() -> None:
    try:
        report = asyncio.run(run(parse_args()))
    except RuntimeError as error:
        raise SystemExit(f"training stopped: {error}") from None
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    if report.get("allow_small"):
        print("warning: demo-sized dataset; this model is for checking the pipeline only")
    if not report.get("saved"):
        print("dry run: nothing saved")


if __name__ == "__main__":
    main()
