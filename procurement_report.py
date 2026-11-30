#!/usr/bin/env python3

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Iterable

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "ah_data.db"
RESOURCES_PATH = BASE_DIR / "procurement_resources.json"
TARGETS_PATH = BASE_DIR / "procurement_targets.json"

LOOKBACK_DAYS = 30
MIN_HISTORY_DAYS = 14
MIN_HISTORY_POINTS = 20

BUY_2X_PERCENTILE_MULTIPLIER = 1.05
BUY_1X_PERCENTILE_MULTIPLIER = 1.05
MAX_DEPTH_PREMIUM = 0.15


def percentile(values: Iterable[int], fraction: float) -> float | None:
    ordered = sorted(values)

    if not ordered:
        return None

    if len(ordered) == 1:
        return float(ordered[0])

    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)

    if lower == upper:
        return float(ordered[lower])

    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def gold(copper: float | int | None) -> str:
    if copper is None:
        return "—"
    return f"{copper / 10000:,.2f}g"


def calculate_vwap(
    levels: list[tuple[int, int]],
    target_quantity: int,
) -> dict:
    remaining = target_quantity
    bought = 0
    total_cost = 0
    ceiling = None

    for unit_price, quantity in levels:
        take = min(remaining, quantity)

        if take <= 0:
            continue

        bought += take
        total_cost += unit_price * take
        remaining -= take
        ceiling = unit_price

        if remaining == 0:
            break

    return {
        "target": target_quantity,
        "bought": bought,
        "missing": remaining,
        "vwap": total_cost / bought if bought else None,
        "ceiling": ceiling,
        "total_cost": total_cost,
    }


def load_configuration() -> list[dict]:
    resources = json.loads(
        RESOURCES_PATH.read_text(encoding="utf-8")
    )
    targets = json.loads(
        TARGETS_PATH.read_text(encoding="utf-8")
    )

    resource_map = {
        row["id"]: row
        for row in resources
    }

    configured = []

    for target in targets:
        item_id = target["item_id"]
        resource = resource_map.get(item_id)

        if resource is None:
            raise RuntimeError(
                f"Item ID {item_id} відсутній у procurement_resources.json"
            )

        configured.append({
            **resource,
            **target,
        })

    return configured


def get_latest_depth_timestamp(
    db: sqlite3.Connection,
    region: str,
) -> str | None:
    row = db.execute(
        """
        SELECT MAX(timestamp)
        FROM commodity_depth
        WHERE region=?
        """,
        (region,),
    ).fetchone()

    return row[0] if row else None


def get_levels(
    db: sqlite3.Connection,
    region: str,
    item_id: int,
    timestamp: str,
) -> list[tuple[int, int]]:
    return db.execute(
        """
        SELECT unit_price, quantity
        FROM commodity_depth
        WHERE region=?
          AND item_id=?
          AND timestamp=?
        ORDER BY unit_price
        """,
        (region, item_id, timestamp),
    ).fetchall()


def get_history(
    db: sqlite3.Connection,
    region: str,
    item_id: int,
    latest_timestamp: str,
) -> list[tuple[str, int]]:
    return db.execute(
        """
        SELECT timestamp, min_price
        FROM commodity_prices
        WHERE region=?
          AND item_id=?
          AND timestamp >= datetime(?, ?)
        ORDER BY timestamp
        """,
        (
            region,
            item_id,
            latest_timestamp,
            f"-{LOOKBACK_DAYS} days",
        ),
    ).fetchall()


def history_span_days(history: list[tuple[str, int]]) -> float:
    if len(history) < 2:
        return 0.0

    first = datetime.strptime(history[0][0], "%Y-%m-%d %H:%M:%S")
    last = datetime.strptime(history[-1][0], "%Y-%m-%d %H:%M:%S")

    return (last - first).total_seconds() / 86400


def determine_signal(
    history: list[tuple[str, int]],
    one_x: dict,
    two_x: dict,
    minimum_price: int,
) -> tuple[str, str]:
    span = history_span_days(history)

    if (
        len(history) < MIN_HISTORY_POINTS
        or span < MIN_HISTORY_DAYS
    ):
        return (
            "WARMUP",
            f"{len(history)} points / {span:.1f} days",
        )

    historical_prices = [price for _, price in history]

    p10 = percentile(historical_prices, 0.10)
    p25 = percentile(historical_prices, 0.25)
    median = percentile(historical_prices, 0.50)

    if one_x["missing"] > 0:
        return (
            "NO DEPTH",
            f"missing {one_x['missing']:,} for 1x",
        )

    one_x_premium = (
        one_x["vwap"] / minimum_price - 1
        if minimum_price
        else float("inf")
    )

    if two_x["missing"] == 0:
        two_x_premium = (
            two_x["vwap"] / minimum_price - 1
            if minimum_price
            else float("inf")
        )

        if (
            p10 is not None
            and two_x["vwap"]
            <= p10 * BUY_2X_PERCENTILE_MULTIPLIER
            and two_x_premium <= MAX_DEPTH_PREMIUM
        ):
            return (
                "BUY 2X",
                f"2x VWAP <= P10+5%; depth +{two_x_premium:.1%}",
            )

    if (
        p25 is not None
        and one_x["vwap"]
        <= p25 * BUY_1X_PERCENTILE_MULTIPLIER
        and one_x_premium <= MAX_DEPTH_PREMIUM
    ):
        return (
            "BUY 1X",
            f"1x VWAP <= P25+5%; depth +{one_x_premium:.1%}",
        )

    if median is not None and one_x["vwap"] <= median:
        return (
            "WATCH",
            "below 30-day median, but not near low",
        )

    return (
        "HOLD",
        "above procurement threshold",
    )


def print_region(
    db: sqlite3.Connection,
    region: str,
    resources: list[dict],
) -> None:
    latest_timestamp = get_latest_depth_timestamp(db, region)

    print()
    print("=" * 168)
    print(
        f"{region.upper()} PROCUREMENT REPORT"
        f" | depth={latest_timestamp or 'NONE'} UTC"
        f" | history={LOOKBACK_DAYS}d"
    )
    print("=" * 168)

    if latest_timestamp is None:
        print("Немає commodity_depth знімків.")
        return

    header = (
        f"{'Resource':34}"
        f"{'Target':>9}"
        f"{'Min':>13}"
        f"{'VWAP 1x':>13}"
        f"{'Ceil 1x':>13}"
        f"{'Cost 1x':>15}"
        f"{'VWAP 2x':>13}"
        f"{'Ceil 2x':>13}"
        f"{'History':>11}"
        f"{'Signal':>11}"
    )

    print(header)
    print("-" * len(header))

    for resource in resources:
        item_id = resource["item_id"]
        name = f'{resource["name"]} {resource["quality"]}'
        target = resource.get("target_qty")

        levels = get_levels(
            db,
            region,
            item_id,
            latest_timestamp,
        )

        if not levels:
            print(f"{name[:34]:34} NO CURRENT DEPTH")
            continue

        minimum_price = levels[0][0]
        history = get_history(
            db,
            region,
            item_id,
            latest_timestamp,
        )

        if target is None:
            print(
                f"{name[:34]:34}"
                f"{'—':>9}"
                f"{gold(minimum_price):>13}"
                f"{'—':>13}"
                f"{'—':>13}"
                f"{'—':>15}"
                f"{'—':>13}"
                f"{'—':>13}"
                f"{len(history):>11}"
                f"{'NO TARGET':>11}"
            )
            continue

        one_x = calculate_vwap(levels, target)
        two_x = calculate_vwap(levels, target * 2)

        signal, reason = determine_signal(
            history,
            one_x,
            two_x,
            minimum_price,
        )

        cost_one_x_gold = (
            one_x["total_cost"] / 10000
            if one_x["missing"] == 0
            else None
        )

        print(
            f"{name[:34]:34}"
            f"{target:>9,}"
            f"{gold(minimum_price):>13}"
            f"{gold(one_x['vwap']):>13}"
            f"{gold(one_x['ceiling']):>13}"
            f"{cost_one_x_gold:>14,.0f}g"
            f"{gold(two_x['vwap']):>13}"
            f"{gold(two_x['ceiling']):>13}"
            f"{len(history):>11}"
            f"{signal:>11}"
        )

        print(f"{'':34}  ↳ {reason}")


def main() -> None:
    resources = load_configuration()

    db = sqlite3.connect(DB_PATH)

    try:
        for region in ("eu", "us"):
            print_region(db, region, resources)
    finally:
        db.close()


if __name__ == "__main__":
    main()
