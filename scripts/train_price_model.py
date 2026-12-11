"""Train one shared price model on every active company schema in Postgres.

Examples:
    python scripts/train_price_model.py --stats
    python scripts/train_price_model.py
    python scripts/train_price_model.py --dry-run --schemas dzx
    python scripts/train_price_model.py --since-days 180 --max-bids-per-company 100000
    python scripts/train_price_model.py --schemas dzx --report train_report.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.pricing.dataset import prepare, read_bids  # noqa: E402
from app.pricing.extract import list_tenants, schema_counts  # noqa: E402
from app.pricing.fit import train_model, write_report  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--schemas", help="comma-separated schema names; default: active companies")
    parser.add_argument("--all-companies", action="store_true", help="ignore the company status filter")
    parser.add_argument("--active-status", default="active", help="value of company_company.status to keep")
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
    parser.add_argument("--since-days", type=int, default=365, help="0 = all history")
    parser.add_argument(
        "--max-bids-per-company", type=int, default=100_000, help="newest bids per company; 0 = no cap"
    )
    parser.add_argument("--zones-days", type=int, default=120, help="load feed window for zones")
    parser.add_argument("--places-days", type=int, default=365, help="load window for postal points")
    parser.add_argument(
        "--max-loads-per-company", type=int, default=200_000, help="loads scanned per company; 0 = no cap"
    )
    parser.add_argument("--trucks-days", type=int, default=180, help="vehicle history window for zones")
    parser.add_argument("--dry-run", action="store_true", help="holdout check only, save nothing")
    parser.add_argument(
        "--allow-small",
        action="store_true",
        help="demo/smoke run: label every company, skip holdout, need one win",
    )
    parser.add_argument("--stats", action="store_true", help="print bids/loads/orders per company and exit")
    parser.add_argument(
        "--check",
        action="store_true",
        help="build the bid table with the limits and print per-company labeled wins, then exit",
    )
    parser.add_argument("--report", help="also write the JSON report to this file")
    return parser.parse_args()


async def collect_stats(conn, schemas: list[str], since: datetime | None, months: int) -> dict[str, dict]:
    def per_month(value: int | None) -> str:
        return "-" if value is None else f"{value / months:.0f}"

    print(f"{'schema':<24} {'bids':>10} {'bids/mo':>9} {'loads':>10} {'loads/mo':>9} {'orders':>8} {'orders/mo':>10}")
    summary: dict[str, dict] = {}
    for schema in schemas:
        try:
            counts = await schema_counts(conn, schema, since)
        except Exception as error:  # noqa: BLE001 - one broken schema must not stop the report
            await conn.rollback()
            print(f"{schema:<24} error: {str(error).splitlines()[0]}")
            continue
        summary[schema] = counts
        bids, loads, orders = counts["bids"], counts["loads"], counts["orders"]
        print(
            f"{schema:<24} {bids or 0:>10} {per_month(bids):>9} {loads or 0:>10} "
            f"{per_month(loads):>9} {orders or 0:>8} {per_month(orders):>10}"
        )
    return summary


async def run(args: argparse.Namespace) -> dict:
    engine = create_async_engine(settings.db.async_db_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            explicit = bool(args.schemas)
            # Explicit --schemas wins over the status filter, so an operator can always train a company.
            schemas = await list_tenants(
                conn,
                settings.tenant_table,
                active_only=not args.all_companies and not explicit,
                active_status=args.active_status,
            )
            if explicit:
                wanted = {name.strip() for name in args.schemas.split(",") if name.strip()}
                schemas = [schema for schema in schemas if schema in wanted]
            if not schemas:
                raise SystemExit(
                    "no company schemas matched; try --all-companies or --active-status <value>"
                )

            since = datetime.now(UTC) - timedelta(days=args.since_days) if args.since_days > 0 else None
            if args.stats:
                months = max(1, round(args.since_days / 30)) if args.since_days > 0 else 1
                return {"schemas": schemas, "stats": await collect_stats(conn, schemas, since, months)}

            if args.check:
                bids = await read_bids(
                    conn, schemas, since=since, max_bids=args.max_bids_per_company or None
                )
                loads = prepare(
                    bids,
                    min_month_loads=args.min_month_loads,
                    min_month_win_rate=args.min_month_win_rate,
                )
                frame = loads.assign(labeled_win=loads.won & loads.labeled)
                stats = frame.groupby("tenant").agg(
                    loads=("won", "size"),
                    wins=("won", "sum"),
                    labeled_wins=("labeled_win", "sum"),
                )
                print(stats.to_string())
                print(
                    f"\nloads: {len(loads)}, wins: {int(loads.won.sum())}, "
                    f"labeled wins: {int(frame.labeled_win.sum())}"
                )
                return {
                    "schemas": schemas,
                    "check": {
                        "loads": len(loads),
                        "wins": int(loads.won.sum()),
                        "labeled_wins": int(frame.labeled_win.sum()),
                        "by_company": stats.to_dict(orient="index"),
                    },
                }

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
            since_days=args.since_days,
            max_bids_per_company=args.max_bids_per_company or None,
            zones_days=args.zones_days,
            places_days=args.places_days,
            max_loads_per_company=args.max_loads_per_company or None,
            trucks_days=args.trucks_days,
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
    if "stats" in report:
        return
    if "check" in report:
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        return
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    if report.get("allow_small"):
        print("warning: demo-sized dataset; this model is for checking the pipeline only")
    if not report.get("saved"):
        print("dry run: nothing saved")


if __name__ == "__main__":
    main()
