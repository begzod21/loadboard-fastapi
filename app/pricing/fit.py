"""Train the shared price model on all company schemas and save a versioned bundle.

One model serves every company: the company schema name is a categorical feature, which
lets a small company borrow behaviour from a large one until its own history is enough.

Usage (see ``scripts/train_price_model.py``):
    python scripts/train_price_model.py            # train on every schema
    python scripts/train_price_model.py --dry-run  # holdout check only
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy.ext.asyncio import AsyncEngine

from .baseline import Baseline, fit_baseline, log_baseline
from .dataset import MIN_MONTH_LOADS, MIN_MONTH_WIN_RATE, load_training_frame
from .features import CATEGORICAL, COLUMNS, MARGIN_COLUMNS, MARKET_COLUMNS, WIN_COLUMNS
from .fuel import Fuel
from .geo import Places
from .pricer import QUANTILES, Pricer
from .tables import build_fuel, build_places, build_zones
from .trend import Trend
from .zones import Zones

DAY = 86400
HOLDOUT_DAYS = 75
HALF_LIFE_DAYS = 180
LEVEL_WINDOW_DAYS = 28
CALIBRATION_DAYS = 30
MIN_PAY = 20
MIN_MARGIN = 20
TREND_WEEKS = 12
MIN_WEEK_BIDS = 30


@dataclass(frozen=True)
class Tables:
    places: Places
    fuel: Fuel
    zones: Zones


def read(dataset: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Training loads and every company win (needed for the broker counter)."""
    everything = dataset.sort_values("bid_ts").reset_index(drop=True)
    wins = everything.loc[everything.won & (everything.broker != "unknown"), ["tenant", "broker", "order_ts"]]
    return everything, wins


def wins_by_broker(wins: pd.DataFrame, until: float) -> dict[str, dict[str, int]]:
    counted = wins[wins.order_ts.fillna(until) <= until].groupby(["tenant", "broker"]).size()
    return {
        tenant: {broker: int(count) for broker, count in group.droplevel(0).items()}
        for tenant, group in counted.groupby(level=0)
    }


def weights(frame: pd.DataFrame, now: float) -> np.ndarray:
    return 0.5 ** ((now - frame.bid_ts.to_numpy()) / DAY / HALF_LIFE_DAYS)


def market_level(frame: pd.DataFrame, baseline: Baseline) -> tuple[np.ndarray, dict[str, float]]:
    """Bid deviation from the base curve over the preceding 28 days, per row."""
    residual = (np.log(frame.bid_price) - log_baseline(baseline, frame.vehicle_class, frame.miles)).clip(
        -1, 1
    )
    day = (frame.bid_ts // DAY).astype(int)
    levels = np.zeros(len(frame))
    latest: dict[str, float] = {}
    for klass, rows in frame.groupby("vehicle_class").indices.items():
        daily = pd.DataFrame({"day": day.iloc[rows], "residual": residual.iloc[rows]}).groupby("day").residual
        totals = daily.agg(["sum", "count"])
        totals = totals.reindex(range(totals.index.min(), totals.index.max() + 2), fill_value=0)
        window = totals.rolling(LEVEL_WINDOW_DAYS, min_periods=1).sum().shift(1)
        level = (window["sum"] / window["count"]).fillna(0.0)
        levels[rows] = level.reindex(day.iloc[rows]).to_numpy()
        latest[klass] = float(level.iloc[-1])
    return levels, latest


def regressor(alpha: float):
    from catboost import CatBoostRegressor

    return CatBoostRegressor(
        loss_function=f"Quantile:alpha={alpha}",
        iterations=700,
        learning_rate=0.05,
        depth=6,
        cat_features=CATEGORICAL,
        random_seed=0,
        verbose=0,
    )


def fit_quantile(
    rows: pd.DataFrame, columns: list[str], target: np.ndarray, alpha: float, now: float
) -> tuple[Any, float]:
    """Quantile model plus the offset that makes it match the last month honestly."""
    recent = (rows.bid_ts >= now - CALIBRATION_DAYS * DAY).to_numpy()
    if recent.sum() < 10 or (~recent).sum() < 10:
        model = regressor(alpha).fit(rows[columns], target, sample_weight=weights(rows, now))
        return model, 0.0
    past = regressor(alpha).fit(
        rows[~recent][columns], target[~recent], sample_weight=weights(rows[~recent], now)
    )
    shift = float(np.quantile(target[recent] - past.predict(rows[recent][columns]), alpha))
    model = regressor(alpha).fit(rows[columns], target, sample_weight=weights(rows, now))
    return model, shift


def market_trend(frame: pd.DataFrame, baseline: Baseline) -> Trend:
    ratio = (np.log(frame.bid_price) - log_baseline(baseline, frame.vehicle_class, frame.miles)).clip(-1, 1)
    week = pd.to_datetime(frame.bid_ts, unit="s").dt.to_period("W-SUN").dt.start_time.dt.date.astype(str)
    weekly = ratio.groupby([week, frame.vehicle_class]).agg(["mean", "size"])
    level = weekly["mean"].where(weekly["size"] >= MIN_WEEK_BIDS).unstack().sort_index().ffill().bfill()
    recent = np.exp(level.tail(TREND_WEEKS)).round(4).fillna(1.0)
    return Trend(
        weeks=list(recent.index),
        levels={klass: [float(value) for value in recent[klass]] for klass in recent.columns},
    )


def label_summary(train: pd.DataFrame) -> str:
    """Bids, wins and labeled wins per company, for a readable failure message."""
    frame = train.assign(labeled_win=train.won & train.labeled)
    stats = frame.groupby("tenant").agg(
        bids=("won", "size"),
        wins=("won", "sum"),
        labeled_wins=("labeled_win", "sum"),
    )
    return stats.to_string()


def fit_pricer(
    train: pd.DataFrame,
    wins: pd.DataFrame,
    now: float,
    version: str,
    tables: Tables,
    min_wins: int = 50,
) -> Pricer:
    """Fit every model on one dataset. Prices are deviations from curve and market level."""
    labeled = train[train.labeled]
    won = train[train.won & train.labeled]
    if won.empty:
        raise RuntimeError(
            "no labeled wins: a company-month counts only when it reaches the labeling "
            "threshold (by default >=300 bids and >=1% wins). Per company:\n"
            + label_summary(train)
            + "\nLower --min-month-loads/--min-month-win-rate, or pass --allow-small for a demo run."
        )
    if len(won) < min_wins:
        raise RuntimeError(
            f"only {len(won)} labeled wins (need {min_wins}). Per company:\n"
            + label_summary(train)
            + "\nPass --min-wins, lower --min-month-loads/--min-month-win-rate, "
            "or use --allow-small for a demo run."
        )

    baseline = fit_baseline(train, weights(train, now))
    level, latest = market_level(train, baseline)
    base = log_baseline(baseline, train.vehicle_class, train.miles) + level

    accepted = np.log(won.final_price.to_numpy()) - base[won.index]
    price, margin, shifts = {}, {}, {}
    for name, alpha in QUANTILES.items():
        price[name], shifts[name] = fit_quantile(won, MARKET_COLUMNS, accepted, alpha, now)

    asked = won.assign(
        rel_driver=np.log(won.bid_driver_price) - base[won.index],
        margin=won.final_price - won.bid_driver_price,
    )
    asked = asked[asked.margin >= MIN_MARGIN]
    if asked.empty:
        raise RuntimeError(
            "no winning bid has a believable driver price and a margin of at least "
            f"${MIN_MARGIN}: cannot train the margin model"
        )
    kept = np.log(asked.margin.to_numpy()) - base[asked.index]
    for name, alpha in QUANTILES.items():
        margin[name], shifts[f"margin_{name}"] = fit_quantile(asked, MARGIN_COLUMNS, kept, alpha, now)

    paid = won.dropna(subset="driver_price")
    paid = paid[paid.driver_price - paid.fuel_cost >= MIN_PAY]
    if paid.empty:
        raise RuntimeError(
            f"no winning bid has a driver pay above fuel by at least ${MIN_PAY}: "
            "cannot train the driver pay model"
        )
    driver, shifts["driver"] = fit_quantile(
        paid, COLUMNS, np.log(paid.driver_price - paid.fuel_cost).to_numpy() - base[paid.index], 0.5, now
    )

    from catboost import CatBoostClassifier

    labeled_win = labeled.assign(rel_price=np.log(labeled.bid_price) - base[labeled.index])
    win = CatBoostClassifier(
        iterations=900,
        learning_rate=0.05,
        depth=6,
        cat_features=[name for name in CATEGORICAL if name in WIN_COLUMNS],
        monotone_constraints={"rel_price": -1},
        random_seed=0,
        verbose=0,
    ).fit(labeled_win[WIN_COLUMNS], labeled_win.won.astype(int), sample_weight=weights(labeled_win, now))

    return Pricer(
        version=version,
        trained_until=datetime.fromtimestamp(now, UTC),
        baseline=baseline,
        level=latest,
        shifts=shifts,
        broker_wins=wins_by_broker(wins, now),
        price=price,
        margin=margin,
        driver=driver,
        win=win,
        places=tables.places,
        fuel=tables.fuel,
        zones=tables.zones,
        trend=market_trend(train, baseline),
    )


def evaluate(pricer: Pricer, test: pd.DataFrame) -> dict[str, Any]:
    """Holdout sanity metrics: corridor coverage, driver pay error and win-model AUC."""
    from sklearn.metrics import log_loss, roc_auc_score

    won = test[test.won & test.labeled]
    report: dict[str, Any] = {"test_loads": len(test), "test_wins": len(won)}
    if not won.empty:
        base = log_baseline(pricer.baseline, won.vehicle_class, won.miles) + won.vehicle_class.map(
            pricer.level
        ).to_numpy()
        offsets = {
            name: model.predict(won[MARKET_COLUMNS]) + pricer.shifts[name] for name, model in pricer.price.items()
        }
        actual = np.log(won.final_price).to_numpy() - base
        report["price"] = {
            "inside_corridor": float(((actual >= offsets["low"]) & (actual <= offsets["high"])).mean()),
            "below": float((actual < offsets["low"]).mean()),
            "above": float((actual > offsets["high"]).mean()),
            "median_abs_error": float(np.median(np.abs(np.exp(offsets["mid"] - actual) - 1))),
        }
        paid = won.dropna(subset="driver_price")
        if not paid.empty:
            base_paid = log_baseline(pricer.baseline, paid.vehicle_class, paid.miles) + paid.vehicle_class.map(
                pricer.level
            ).to_numpy()
            predicted = paid.fuel_cost + np.exp(
                pricer.driver.predict(paid[COLUMNS]) + pricer.shifts["driver"] + base_paid
            )
            report["driver"] = {
                "test_wins": len(paid),
                "median_abs_error": float(np.median(np.abs(predicted / paid.driver_price - 1))),
            }
    labeled = test[test.labeled]
    if not labeled.empty and labeled.won.nunique() == 2:
        base_labeled = log_baseline(pricer.baseline, labeled.vehicle_class, labeled.miles) + labeled.vehicle_class.map(
            pricer.level
        ).to_numpy()
        chance = pricer.win.predict_proba(
            labeled.assign(rel_price=np.log(labeled.bid_price) - base_labeled)[WIN_COLUMNS]
        )[:, 1]
        outcome = labeled.won.astype(int).to_numpy()
        report["win"] = {
            "test_loads": len(labeled),
            "auc": float(roc_auc_score(outcome, chance)),
            "log_loss": float(log_loss(outcome, chance)),
        }
    return report


async def train_model(
    engine: AsyncEngine,
    schemas: list[str],
    models_dir: Path,
    fuel_csv: Path | None = None,
    dry_run: bool = False,
    holdout_days: int = HOLDOUT_DAYS,
    allow_small: bool = False,
    min_wins: int = 50,
    min_month_loads: int = MIN_MONTH_LOADS,
    min_month_win_rate: float = MIN_MONTH_WIN_RATE,
    since_days: int = 365,
    max_bids_per_company: int | None = 100_000,
    zones_days: int = 120,
    places_days: int = 365,
    max_loads_per_company: int | None = 200_000,
    trucks_days: int = 180,
) -> dict[str, Any]:
    """Build the dataset, optionally backtest, fit the final model and point ``current`` at it.

    ``allow_small`` is a demo/smoke switch: labels every tenant from its first bid (or
    first win), skips the holdout and needs only one labeled win. The resulting model is
    for checking the pipeline, not for pricing.
    """
    if allow_small:
        holdout_days = 0
    now_dt = datetime.now(UTC)
    since = now_dt - timedelta(days=since_days) if since_days > 0 else None
    zones_since = now_dt - timedelta(days=zones_days) if zones_days > 0 else None
    places_since = now_dt - timedelta(days=places_days) if places_days > 0 else None
    async with engine.connect() as conn:
        places = await build_places(
            conn, schemas, since=places_since, max_loads=max_loads_per_company
        )
        fuel = build_fuel(fuel_csv, end=now_dt)
        zones = await build_zones(
            conn,
            schemas,
            places,
            now_dt,
            since=zones_since,
            max_loads=max_loads_per_company,
            trucks_days=trucks_days,
        )
        dataset = await load_training_frame(
            conn,
            schemas,
            fuel,
            zones,
            force_labels=allow_small,
            min_month_loads=min_month_loads,
            min_month_win_rate=min_month_win_rate,
            since=since,
            max_bids=max_bids_per_company,
        )

    frame, wins = read(dataset)
    now = float(frame.bid_ts.max())
    version = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    tables = Tables(places=places, fuel=fuel, zones=zones)
    report: dict[str, Any] = {
        "version": version,
        "schemas": list(schemas),
        "loads": len(frame),
        "wins": int(frame.won.sum()),
        "trained_until": datetime.fromtimestamp(float(frame.bid_ts.max()), UTC).isoformat(),
        "limits": {
            "since_days": since_days,
            "max_bids_per_company": max_bids_per_company,
            "zones_days": zones_days,
            "places_days": places_days,
            "max_loads_per_company": max_loads_per_company,
            "trucks_days": trucks_days,
        },
    }
    if allow_small:
        report["allow_small"] = True
        report["warning"] = "demo-sized dataset: the model is for checking the pipeline, not for pricing"

    min_wins = 1 if allow_small else min_wins
    report["min_wins"] = min_wins
    report["min_month_loads"] = min_month_loads
    report["min_month_win_rate"] = min_month_win_rate
    if holdout_days > 0:
        cutoff = now - holdout_days * DAY
        train = frame[frame.bid_ts < cutoff].reset_index(drop=True)
        test = frame[frame.bid_ts >= cutoff].reset_index(drop=True)
        if not train.empty and not test.empty:
            # The holdout is a sanity check: on a small company it may not have enough
            # wins of its own. That must not stop the final model on the full history.
            try:
                backtest = fit_pricer(train, wins, cutoff, "backtest", tables, min_wins=min_wins)
            except RuntimeError as error:
                report["holdout"] = {
                    "train_until": datetime.fromtimestamp(cutoff, UTC).date().isoformat(),
                    "train_loads": len(train),
                    "skipped": str(error).splitlines()[0],
                }
            else:
                report["holdout"] = {
                    "train_until": datetime.fromtimestamp(cutoff, UTC).date().isoformat(),
                    "train_loads": len(train),
                    **evaluate(backtest, test),
                }

    if dry_run:
        return report

    pricer = fit_pricer(frame, wins, now, version, tables, min_wins=min_wins)
    target = models_dir / version
    pricer.save(target, report)
    models_dir.mkdir(parents=True, exist_ok=True)
    (models_dir / "current").write_text(version + "\n")
    report["saved"] = str(target)
    return report


def write_report(report: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n")
