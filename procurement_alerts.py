#!/usr/bin/env python3

from __future__ import annotations

import argparse
import html
import json
import sqlite3
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import cost_basis

import alert_policy
from notifier import send_telegram


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "ah_data.db"
RESOURCES_PATH = BASE_DIR / "procurement_resources.json"
TARGETS_PATH = BASE_DIR / "procurement_targets.json"
SETTINGS_PATH = BASE_DIR / "procurement_alert_settings.json"
STATE_PATH = BASE_DIR / "procurement_notifier_state.json"


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json_atomic(path: Path, data) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    temp.replace(path)


def gold(copper: float | int | None) -> str:
    if copper is None:
        return "—"
    return f"{copper / 10000:,.2f}g"


def parse_db_timestamp(value: str) -> datetime:
    return datetime.strptime(
        value,
        "%Y-%m-%d %H:%M:%S",
    ).replace(tzinfo=timezone.utc)


def resource_label(resource: dict) -> str:
    quality = resource.get("quality", "")
    suffix = f" {quality}" if quality not in ("", "none", None) else ""
    return f'{resource["name"]}{suffix}'


def load_configuration():
    resources = load_json(RESOURCES_PATH, [])
    targets = load_json(TARGETS_PATH, [])
    settings = load_json(SETTINGS_PATH, {})

    resource_map = {row["id"]: row for row in resources}

    groups = {}

    for target in targets:
        quantity = target.get("target_qty")
        if quantity is None:
            continue

        item_id = target["item_id"]
        resource = resource_map.get(item_id)

        if resource is None:
            raise RuntimeError(
                f"Item ID {item_id} відсутній у procurement_resources.json"
            )

        group_key = target.get("alternative_group") or str(item_id)

        if group_key not in groups:
            groups[group_key] = {
                "key": group_key,
                "target_qty": quantity,
                "members": [],
            }

        if groups[group_key]["target_qty"] != quantity:
            raise RuntimeError(
                f"Різні target_qty в alternative group {group_key}"
            )

        groups[group_key]["members"].append({
            **resource,
            **target,
        })

    return list(groups.values()), settings, targets


def calculate_vwap(
    levels: list[tuple[int, int]],
    target_quantity: int,
) -> dict:
    """Ціна на потрібний обсяг за стелею закупівлі (+20% від низу ринку).

    Це обгортка над `cost_basis`, а не власний розрахунок. Раніше тут була
    друга копія логіки — без стелі, і вона пережила фікс 07.08. Наслідок був
    не в одному поганому листі: VWAP із фантазійних рівнів лягав у ряд, з
    якого рахуються `best_price` і `median_price`, тобто **аномалія
    отруювала базу порівняння** й робила звичайну ціну «сильною». Замір за
    72 год: 18 зрізів із 1184 мали VWAP вище стелі, найгірший — 19.6x від
    найдешевшого.
    """
    if not levels:
        return {"bought": 0, "missing": target_quantity, "vwap": None,
                "ceiling": None, "min_price": None, "total_cost": 0}

    ordered = sorted(levels)
    cap_price = cost_basis._market_floor(ordered) * cost_basis.CAP_MULTIPLE

    remaining = target_quantity
    total_cost = 0
    bought = 0
    ceiling = None

    for unit_price, quantity in ordered:
        if unit_price > cap_price:
            continue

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
        "bought": bought,
        "missing": remaining,
        "vwap": total_cost / bought if bought else None,
        "ceiling": ceiling,
        "min_price": ordered[0][0],
        "cap_price": cap_price,
        "total_cost": total_cost,
    }


def load_member_series(
    db: sqlite3.Connection,
    region: str,
    item_id: int,
    cutoff: str,
) -> dict[str, list[tuple[int, int]]]:
    rows = db.execute(
        """
        SELECT timestamp, unit_price, quantity
        FROM commodity_depth
        WHERE region=?
          AND item_id=?
          AND timestamp>=?
        ORDER BY timestamp, unit_price
        """,
        (region, item_id, cutoff),
    ).fetchall()

    grouped = defaultdict(list)

    for timestamp, unit_price, quantity in rows:
        grouped[timestamp].append((unit_price, quantity))

    return grouped


def build_group_series(
    db: sqlite3.Connection,
    region: str,
    group: dict,
    cutoff: str,
) -> dict[str, dict]:
    candidates_by_timestamp = defaultdict(list)
    target_quantity = group["target_qty"]

    for member in group["members"]:
        member_series = load_member_series(
            db,
            region,
            member["item_id"],
            cutoff,
        )

        for timestamp, levels in member_series.items():
            result = calculate_vwap(levels, target_quantity)

            if result["missing"] > 0:
                continue

            candidates_by_timestamp[timestamp].append({
                **result,
                "member": member,
                "label": resource_label(member),
            })

    selected = {}

    for timestamp, candidates in candidates_by_timestamp.items():
        selected[timestamp] = min(
            candidates,
            key=lambda row: row["vwap"],
        )

    return selected


def floor_reference(values: list[float], settings: dict) -> float:
    """Рівень, від якого рахується «біля дна».

    НЕ мінімум ряду. Мінімум за два тижні — це, як правило, одногодинний
    викид: 03.09 «дно» EU Dawn Crystal Q2 було 171з при робочому коридорі
    510–560з, а EU Majestic Claw 42з існувало рівно один зріз. Вимагати
    «будь у межах кількох відсотків від такого дна» — вимагати попадання у
    випадковий сплеск, тому умова майже ніколи не виконувалась (замір 03.09:
    2.7% часу).

    Беремо процентиль: рівень, дешевший за який ринок бував лише в
    `100 - p`% зрізів. Це те саме «дешево», але відтворюване.

    Рішення власника 2026-09-03: p10, допуск 3%.
    """
    percentile = settings.get("near_low_baseline_percentile")

    if not percentile or len(values) < 10:
        # Немає налаштування або ряд коротший за один крок процентиля —
        # чесно відкочуємось на мінімум, а не вигадуємо рівень з трьох точок.
        return min(values)

    index = round(percentile / 10) - 1
    return statistics.quantiles(values, n=10)[max(0, min(index, 8))]


def cooldown_passed(
    last_alert_at: str | None,
    now: datetime,
    cooldown_hours: float,
) -> bool:
    if not last_alert_at:
        return True

    try:
        previous = datetime.fromisoformat(last_alert_at)
    except Exception:
        return True

    return now - previous >= timedelta(hours=cooldown_hours)


def recommendation_factor(
    current: float,
    median_price: float,
    near_low: bool,
    settings: dict,
) -> float:
    if not near_low:
        return 0.0

    exceptional = (
        current
        <= median_price
        * (1 - settings["exceptional_below_median_percent"] / 100)
    )

    strong = (
        current
        <= median_price
        * (1 - settings["strong_below_median_percent"] / 100)
    )

    if exceptional:
        return 1.0

    if strong:
        return 0.5

    return 0.25


def send_batches(header: str, blocks: list[str]) -> None:
    batch = header

    for block in blocks:
        addition = block + "\n\n"

        if len(batch) + len(addition) > 3900:
            send_telegram(batch.rstrip(), 'procurement')
            batch = addition
        else:
            batch += addition

    if batch.strip():
        send_telegram(batch.rstrip(), 'procurement')


def run_opportunity_check() -> None:
    # Гейт стоїть ДО читання стану: якби ми порахували переходи вночі й лише
    # не відправили лист, перехід «ціна впала» був би спожитий, і о 09:00
    # сигналу вже не було б — правило подієве, повторно воно не спрацює.
    reason = alert_policy.blocked('procurement')
    if reason:
        print(f'Procurement opportunities: пропущено — {reason}')
        return

    groups, settings, _ = load_configuration()
    state = load_json(STATE_PATH, {})

    now = datetime.now(timezone.utc)
    timezone_name = settings.get("timezone", "Europe/Kyiv")
    local_now = now.astimezone(ZoneInfo(timezone_name))

    lookback_hours = settings["lookback_hours"]
    cutoff = (
        now - timedelta(hours=lookback_hours)
    ).strftime("%Y-%m-%d %H:%M:%S")

    alerts = []

    db = sqlite3.connect(DB_PATH)

    try:
        for region in ("eu", "us"):
            for group in groups:
                series_map = build_group_series(
                    db,
                    region,
                    group,
                    cutoff,
                )

                if not series_map:
                    continue

                timestamps = sorted(series_map)
                latest_timestamp = timestamps[-1]
                current_row = series_map[latest_timestamp]

                values = [
                    series_map[timestamp]["vwap"]
                    for timestamp in timestamps
                ]

                first_time = parse_db_timestamp(timestamps[0])
                last_time = parse_db_timestamp(timestamps[-1])
                span_hours = (
                    last_time - first_time
                ).total_seconds() / 3600

                enough_history = (
                    len(values) >= settings["minimum_points"]
                    and span_hours >= settings["minimum_span_hours"]
                )

                best_price = min(values)
                median_price = statistics.median(values)
                current_price = current_row["vwap"]
                # Рішення — від відтворюваного рівня, показ — від справжнього
                # мінімуму: інакше в листі стояло б число, якого на ринку не було.
                reference_price = floor_reference(values, settings)

                near_low = (
                    current_price
                    <= reference_price
                    * (1 + settings["near_low_percent"] / 100)
                )

                strong = (
                    near_low
                    and current_price
                    <= median_price
                    * (
                        1
                        - settings["strong_below_median_percent"] / 100
                    )
                )

                state_key = f"{region}:{group['key']}"
                previous = state.get(state_key, {})

                near_transition = (
                    enough_history
                    and near_low
                    and previous.get("near_low") is False
                )

                strong_transition = (
                    enough_history
                    and strong
                    and previous.get("strong") is False
                )

                readiness_strong = (
                    enough_history
                    and strong
                    and not previous.get("history_ready", False)
                )

                last_alert_vwap = previous.get("last_alert_vwap")

                improved_enough = (
                    enough_history
                    and near_low
                    and last_alert_vwap is not None
                    and current_price
                    <= last_alert_vwap
                    * (
                        1
                        - settings["realert_improvement_percent"] / 100
                    )
                )

                cooldown_ok = cooldown_passed(
                    previous.get("last_alert_at"),
                    now,
                    settings["cooldown_hours"],
                )

                should_alert = (
                    improved_enough
                    or (
                        cooldown_ok
                        and (
                            near_transition
                            or strong_transition
                            or readiness_strong
                        )
                    )
                )

                factor = recommendation_factor(
                    current_price,
                    median_price,
                    near_low,
                    settings,
                )

                state[state_key] = {
                    **previous,
                    "last_seen_at": now.isoformat(),
                    "last_depth_timestamp": latest_timestamp,
                    "last_vwap": current_price,
                    "near_low": near_low,
                    "strong": strong,
                    "history_ready": enough_history,
                    "history_points": len(values),
                    "history_span_hours": round(span_hours, 2),
                }

                # Перший запуск лише створює baseline.
                if not previous:
                    continue

                if not should_alert or factor <= 0:
                    continue

                recommendation_quantity = round(
                    group["target_qty"] * factor
                )

                median_delta = (
                    current_price / median_price - 1
                ) * 100

                best_delta = (
                    current_price / best_price - 1
                ) * 100

                reference_delta = (
                    current_price / reference_price - 1
                ) * 100

                slippage = (
                    current_price / current_row["min_price"] - 1
                ) * 100

                alerts.append({
                    "region": region,
                    "label": current_row["label"],
                    "target_qty": group["target_qty"],
                    "recommendation_qty": recommendation_quantity,
                    "factor": factor,
                    "current": current_price,
                    "best": best_price,
                    "median": median_price,
                    "median_delta": median_delta,
                    "best_delta": best_delta,
                    "reference": reference_price,
                    "reference_delta": reference_delta,
                    "window_days": round(lookback_hours / 24),
                    "min_price": current_row["min_price"],
                    "ceiling": current_row["ceiling"],
                    "slippage": slippage,
                    "points": len(values),
                    "span_hours": span_hours,
                })

                state[state_key]["last_alert_at"] = now.isoformat()
                state[state_key]["last_alert_vwap"] = current_price

    finally:
        db.close()

    save_json_atomic(STATE_PATH, state)

    if not alerts:
        print("Procurement opportunities: немає нових сигналів")
        return

    alerts.sort(
        key=lambda row: (
            -row["factor"],
            row["median_delta"],
        )
    )

    blocks = []

    for alert in alerts:
        warning = (
            " ⚠️ depth"
            if alert["slippage"]
            > settings["maximum_depth_slippage_percent"]
            else ""
        )

        blocks.append(
            f'🟢 <b>{alert["region"].upper()} — '
            f'{html.escape(alert["label"])}</b>{warning}\n'
            f'VWAP: <b>{gold(alert["current"])}</b> '
            f'за потрібний обсяг; min {gold(alert["min_price"])}, '
            f'max {gold(alert["ceiling"])}\n'
            f'До дешевого рівня: {alert["reference_delta"]:+.1f}% '
            f'({gold(alert["reference"])}) • '
            f'до мінімуму за {alert["window_days"]} дн: '
            f'+{alert["best_delta"]:.1f}% • '
            f'до медіани: {alert["median_delta"]:+.1f}% • '
            f'depth: +{alert["slippage"]:.1f}%\n'
            f'Рекомендація: докупити до '
            f'<b>{alert["recommendation_qty"]:,} шт.</b> '
            f'({alert["factor"]:.2g}× докрафту)'
        )

    header = (
        f'📉 <b>GoldOps: локальна можливість закупівлі</b>\n'
        f'{local_now.strftime("%d.%m.%Y %H:%M")} '
        f'{html.escape(timezone_name)}\n\n'
    )

    send_batches(header, blocks)
    print(f"Procurement opportunities: відправлено {len(alerts)}")


def run_friday_report(force: bool = False) -> None:
    groups, settings, targets = load_configuration()
    state = load_json(STATE_PATH, {})

    now = datetime.now(timezone.utc)
    timezone_name = settings.get("timezone", "Europe/Kyiv")
    local_now = now.astimezone(ZoneInfo(timezone_name))

    if not force:
        if local_now.weekday() != 4:
            print("Friday report: сьогодні не п’ятниця")
            return

        if not (
            settings["friday_start_hour"]
            <= local_now.hour
            <= settings["friday_end_hour"]
        ):
            print("Friday report: поза часовим вікном")
            return

        if state.get("last_friday_report") == local_now.date().isoformat():
            print("Friday report: уже відправлений")
            return

    cutoff = (
        now - timedelta(days=7)
    ).strftime("%Y-%m-%d %H:%M:%S")

    db = sqlite3.connect(DB_PATH)

    try:
        for region in ("eu", "us"):
            lines = []
            region_total_copper = 0
            ready_count = 0
            group_count = 0
            longest_span = 0.0

            for group in groups:
                series_map = build_group_series(
                    db,
                    region,
                    group,
                    cutoff,
                )

                if not series_map:
                    lines.append(
                        f'⚠️ {html.escape(group["key"])}: немає depth'
                    )
                    continue

                # Готовність бази порівняння рахуємо тут же: детектор
                # вигоди мовчить, поки ряду мало, і це мовчання ззовні
                # виглядає точнісінько як «можливостей немає». Раз на
                # тиждень воно мусить бути сказане вголос.
                stamps = sorted(series_map)
                group_count += 1
                span_hours = (
                    parse_db_timestamp(stamps[-1])
                    - parse_db_timestamp(stamps[0])
                ).total_seconds() / 3600
                longest_span = max(longest_span, span_hours)

                if (
                    len(stamps) >= settings["minimum_points"]
                    and span_hours >= settings["minimum_span_hours"]
                ):
                    ready_count += 1

                latest_timestamp = stamps[-1]
                row = series_map[latest_timestamp]

                slippage = (
                    row["vwap"] / row["min_price"] - 1
                ) * 100

                marker = (
                    "⚠️"
                    if slippage
                    > settings["maximum_depth_slippage_percent"]
                    else "•"
                )

                total_gold = row["total_cost"] / 10000
                region_total_copper += row["total_cost"]

                lines.append(
                    f'{marker} <b>{html.escape(row["label"])}</b>: '
                    f'{group["target_qty"]:,} шт. × {gold(row["vwap"])} '
                    f'= <b>{total_gold:,.0f}g</b>; '
                    f'max {gold(row["ceiling"])}, '
                    f'depth +{slippage:.1f}%'
                )

            missing_target_names = []

            resource_map = {
                row["id"]: row
                for row in load_json(RESOURCES_PATH, [])
            }

            for target in targets:
                if target.get("target_qty") is None:
                    resource = resource_map.get(target["item_id"])

                    if resource:
                        missing_target_names.append(
                            resource_label(resource)
                        )

            text = (
                f'🛒 <b>GoldOps: п’ятнична закупівля — '
                f'{region.upper()}</b>\n'
                f'{local_now.strftime("%d.%m.%Y %H:%M")} '
                f'{html.escape(timezone_name)}\n\n'
                + "\n".join(lines)
                + f'\n\n<b>Разом 1×:</b> '
                f'{region_total_copper / 10000:,.0f}g'
                + (
                    "\n⚠️ Без target quantity: "
                    + ", ".join(
                        html.escape(name)
                        for name in missing_target_names
                    )
                    if missing_target_names
                    else ""
                )
                + "\n\nЦе поточна виконувана ціна одного докрафту, "
                "а не твердження про історичний мінімум."
                + (
                    f'\n\n📊 База порівняння: готові судити '
                    f'{ready_count} з {group_count} позицій '
                    f'(треба {settings["minimum_span_hours"] / 24:.0f} дн ряду, '
                    f'найдовший зараз {longest_span / 24:.1f} дн). '
                    + (
                        "Сигнали вигоди мовчать не тому, що можливостей "
                        "немає, а тому, що порівнювати ще нема з чим."
                        if ready_count == 0
                        else ""
                    )
                )
            )

            send_telegram(text, 'procurement')

    finally:
        db.close()

    state["last_friday_report"] = local_now.date().isoformat()
    save_json_atomic(STATE_PATH, state)

    print("Friday report: відправлено")


def send_test() -> None:
    send_telegram(
        "✅ <b>GoldOps procurement alerts</b>\n"
        "Telegram працює. Автоматичні закупівлі вимкнені — "
        "система лише аналізує ціни й надсилає рекомендації.",
        'infra',
    )
    print("Telegram test: відправлено")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--scheduled", action="store_true")
    parser.add_argument("--friday", action="store_true")
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()

    if args.test:
        send_test()
        return

    if args.friday:
        run_friday_report(force=True)
        return

    if args.scheduled:
        # Погодинний крон. До 03.09 цей прапорець робив ЛИШЕ п'ятничний звіт,
        # тож нагоди шукались тільки з тригодинного прогону колектора — 47%
        # вікон не мали всередині жодного тику перевірки (замір 03.09).
        # Частоту листів це не піднімає: сигнал подієвий (алерт на переході
        # в зону) і обмежений cooldown_hours — так само, як у restock_alerts.
        run_opportunity_check()
        run_friday_report(force=False)
        return

    run_opportunity_check()


if __name__ == "__main__":
    main()
