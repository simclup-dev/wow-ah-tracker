#!/usr/bin/env python3

from __future__ import annotations

import html
import json
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent

DB_PATH = BASE_DIR / "ah_data.db"
STATE_PATH = BASE_DIR / ".health_state.json"

PROCUREMENT_RESOURCES_PATH = BASE_DIR / "procurement_resources.json"
PROCUREMENT_TARGETS_PATH = BASE_DIR / "procurement_targets.json"
PROCUREMENT_ALERTS_PATH = BASE_DIR / "procurement_alerts.py"
PROCUREMENT_STATE_PATH = BASE_DIR / "procurement_notifier_state.json"
REMOTE_BACKUP_STATE_PATH = BASE_DIR / ".remote_backup_success.json"
REMOTE_BACKUP_SCRIPT_PATH = BASE_DIR / "remote_backup_wow.sh"

SERVICE = "wow-ah-tracker.service"
API_URL = "http://127.0.0.1:5900/api/realms/all"

MAX_DATABASE_AGE = timedelta(hours=5)
MAX_DEPTH_AGE = timedelta(hours=5)
MAX_NOTIFIER_STATE_AGE = timedelta(hours=5)
# 30.10.2026: ПК Наталі часто спить/вимкнений, backup_catchup.sh наздоганяє — тривога лише після 3 діб без копії
MAX_REMOTE_BACKUP_AGE = timedelta(hours=72)

REPEAT_ALERT_AFTER = timedelta(hours=12)

Failure = tuple[str, str]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def add_failure(
    failures: list[Failure],
    code: str,
    message: str,
) -> None:
    failures.append((code, message))


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_state() -> dict:
    return load_json(STATE_PATH, {})


def save_state(state: dict) -> None:
    temporary = Path(str(STATE_PATH) + ".tmp")

    temporary.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    temporary.chmod(0o600)
    temporary.replace(STATE_PATH)


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None

    try:
        result = datetime.fromisoformat(value)

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(timezone.utc)

    except ValueError:
        return None


def parse_database_datetime(value: str | None) -> datetime | None:
    if not value:
        return None

    try:
        return datetime.strptime(
            value,
            "%Y-%m-%d %H:%M:%S",
        ).replace(tzinfo=timezone.utc)

    except ValueError:
        return None


def send_message(text: str) -> None:
    try:
        sys.path.insert(0, str(BASE_DIR))
        from notifier import send_telegram

        send_telegram(text, 'infra')

    except Exception as exc:
        print(f"Telegram health notification failed: {exc}")


def expected_procurement_counts() -> tuple[int, int]:
    resources = load_json(PROCUREMENT_RESOURCES_PATH, [])
    targets = load_json(PROCUREMENT_TARGETS_PATH, [])

    depth_items = {
        row.get("id")
        for row in resources
        if row.get("id")
    }

    target_groups = {
        target.get("alternative_group")
        or str(target.get("item_id"))
        for target in targets
        if target.get("item_id")
        and target.get("target_qty") is not None
    }

    return len(depth_items), len(target_groups) * 2


def check_required_files(
    failures: list[Failure],
    metrics: dict,
) -> None:
    required = [
        DB_PATH,
        PROCUREMENT_RESOURCES_PATH,
        PROCUREMENT_TARGETS_PATH,
        PROCUREMENT_ALERTS_PATH,
        REMOTE_BACKUP_SCRIPT_PATH,
    ]

    missing = [
        str(path)
        for path in required
        if not path.is_file()
    ]

    metrics["required_files_missing"] = missing

    if missing:
        add_failure(
            failures,
            "required_files_missing",
            "required files missing: " + ", ".join(missing),
        )


def check_service(
    failures: list[Failure],
    metrics: dict,
) -> None:
    result = subprocess.run(
        ["systemctl", "is-active", "--quiet", SERVICE],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    active = result.returncode == 0
    metrics["service"] = "active" if active else "inactive"

    if not active:
        add_failure(
            failures,
            "service_inactive",
            f"systemd service is not active: {SERVICE}",
        )


def check_api(
    failures: list[Failure],
    metrics: dict,
) -> None:
    try:
        with urllib.request.urlopen(
            API_URL,
            timeout=15,
        ) as response:
            status = response.status
            payload = json.loads(
                response.read().decode("utf-8")
            )

        metrics["api_http"] = status
        metrics["api_realms"] = (
            len(payload)
            if isinstance(payload, list)
            else None
        )

        if status != 200:
            add_failure(
                failures,
                "api_http",
                f"API returned HTTP {status}",
            )

        elif not isinstance(payload, list):
            add_failure(
                failures,
                "api_invalid_payload",
                "API response is not a list",
            )

        elif not payload:
            add_failure(
                failures,
                "api_empty",
                "API returned an empty realm list",
            )

    except Exception as exc:
        metrics["api_http"] = None

        add_failure(
            failures,
            "api_unavailable",
            f"API unavailable: {exc}",
        )


def check_database(
    failures: list[Failure],
    metrics: dict,
    expected_depth_items: int,
) -> None:
    if not DB_PATH.is_file():
        add_failure(
            failures,
            "database_missing",
            f"database does not exist: {DB_PATH}",
        )
        return

    connection = None

    try:
        connection = sqlite3.connect(
            f"file:{DB_PATH}?mode=ro",
            uri=True,
            timeout=15,
        )

        quick_check = connection.execute(
            "PRAGMA quick_check"
        ).fetchone()[0]

        realm_count = connection.execute(
            "SELECT COUNT(*) FROM realms"
        ).fetchone()[0]

        last_updated = connection.execute(
            "SELECT MAX(last_updated) FROM realms"
        ).fetchone()[0]

        metrics["sqlite_quick_check"] = quick_check
        metrics["database_realms"] = realm_count
        metrics["last_updated"] = last_updated

        if quick_check != "ok":
            add_failure(
                failures,
                "sqlite_integrity",
                f"SQLite quick_check: {quick_check}",
            )

        if realm_count <= 0:
            add_failure(
                failures,
                "database_no_realms",
                "database contains no realms",
            )

        last_update_time = parse_database_datetime(last_updated)

        if last_update_time is None:
            add_failure(
                failures,
                "database_timestamp_missing",
                "database has no valid last_updated timestamp",
            )

        else:
            age = utc_now() - last_update_time

            metrics["database_age_minutes"] = round(
                age.total_seconds() / 60,
                1,
            )

            if age > MAX_DATABASE_AGE:
                add_failure(
                    failures,
                    "database_stale",
                    "realm database is stale: "
                    f"{age.total_seconds() / 3600:.1f} hours old",
                )

        table_exists = connection.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type='table'
              AND name='commodity_depth'
            """
        ).fetchone()

        if not table_exists:
            add_failure(
                failures,
                "commodity_depth_missing",
                "commodity_depth table does not exist",
            )
            return

        depth_metrics = {}

        for region in ("eu", "us"):
            latest_timestamp = connection.execute(
                """
                SELECT MAX(timestamp)
                FROM commodity_depth
                WHERE region=?
                """,
                (region,),
            ).fetchone()[0]

            region_metrics = {
                "timestamp": latest_timestamp,
            }

            if not latest_timestamp:
                add_failure(
                    failures,
                    f"depth_{region}_missing",
                    f"{region.upper()} commodity depth is missing",
                )

                depth_metrics[region] = region_metrics
                continue

            row = connection.execute(
                """
                SELECT
                    COUNT(*) AS rows,
                    COUNT(DISTINCT item_id) AS items,
                    SUM(quantity) AS quantity
                FROM commodity_depth
                WHERE region=?
                  AND timestamp=?
                """,
                (region, latest_timestamp),
            ).fetchone()

            depth_time = parse_database_datetime(
                latest_timestamp
            )

            region_metrics.update(
                {
                    "rows": row[0],
                    "items": row[1],
                    "quantity": row[2],
                }
            )

            if depth_time is None:
                add_failure(
                    failures,
                    f"depth_{region}_timestamp",
                    f"{region.upper()} depth timestamp is invalid",
                )

            else:
                depth_age = utc_now() - depth_time

                region_metrics["age_minutes"] = round(
                    depth_age.total_seconds() / 60,
                    1,
                )

                if depth_age > MAX_DEPTH_AGE:
                    add_failure(
                        failures,
                        f"depth_{region}_stale",
                        f"{region.upper()} commodity depth is stale: "
                        f"{depth_age.total_seconds() / 3600:.1f} hours old",
                    )

            if row[1] < expected_depth_items:
                add_failure(
                    failures,
                    f"depth_{region}_coverage",
                    f"{region.upper()} depth coverage is incomplete: "
                    f"{row[1]}/{expected_depth_items} items",
                )

            if row[0] <= row[1]:
                add_failure(
                    failures,
                    f"depth_{region}_levels",
                    f"{region.upper()} depth has too few price levels: "
                    f"{row[0]} rows for {row[1]} items",
                )

            if not row[2] or row[2] <= 0:
                add_failure(
                    failures,
                    f"depth_{region}_quantity",
                    f"{region.upper()} depth has no market quantity",
                )

            depth_metrics[region] = region_metrics

        metrics["commodity_depth"] = depth_metrics

    except Exception as exc:
        add_failure(
            failures,
            "database_check_failed",
            f"database check failed: {exc}",
        )

    finally:
        if connection is not None:
            connection.close()


def check_procurement_state(
    failures: list[Failure],
    metrics: dict,
    expected_groups: int,
) -> None:
    # Owner 24.10: market alerts off -> procurement_alerts.py exits before saving its state, so the state
    # ages by design. Check it only while the channel is on; a broken policy file is a failure of its own.
    try:
        import alert_policy
        enabled = alert_policy.policy()["procurement"]["enabled"]
    except Exception as exc:
        add_failure(failures, "alert_policy_unreadable", f"alert_policy.json unreadable: {exc}")
        return
    if not enabled:
        metrics["procurement_state"] = "skipped: channel disabled"
        return
    state = load_json(PROCUREMENT_STATE_PATH, None)

    if not isinstance(state, dict):
        add_failure(
            failures,
            "procurement_state_missing",
            "procurement notifier state is missing or invalid",
        )
        return

    entries = {
        key: value
        for key, value in state.items()
        if isinstance(value, dict)
    }

    seen_times = [
        parse_iso_datetime(row.get("last_seen_at"))
        for row in entries.values()
    ]

    seen_times = [
        value
        for value in seen_times
        if value is not None
    ]

    metrics["procurement_state_groups"] = len(entries)
    metrics["procurement_state_seen_groups"] = len(seen_times)

    if len(entries) < expected_groups:
        add_failure(
            failures,
            "procurement_state_coverage",
            "procurement notifier state is incomplete: "
            f"{len(entries)}/{expected_groups} region/groups",
        )

    if len(seen_times) < expected_groups:
        add_failure(
            failures,
            "procurement_state_seen_coverage",
            "procurement notifier has not processed every group: "
            f"{len(seen_times)}/{expected_groups}",
        )

    if not seen_times:
        add_failure(
            failures,
            "procurement_state_no_timestamp",
            "procurement notifier has no last_seen_at timestamps",
        )
        return

    latest_seen = max(seen_times)
    age = utc_now() - latest_seen

    metrics["procurement_state_last_seen"] = (
        latest_seen.isoformat()
    )

    metrics["procurement_state_age_minutes"] = round(
        age.total_seconds() / 60,
        1,
    )

    if age > MAX_NOTIFIER_STATE_AGE:
        add_failure(
            failures,
            "procurement_notifier_stale",
            "procurement notifier state is stale: "
            f"{age.total_seconds() / 3600:.1f} hours old",
        )



def check_remote_backup(
    failures: list[Failure],
    metrics: dict,
) -> None:
    state = load_json(REMOTE_BACKUP_STATE_PATH, None)

    if not isinstance(state, dict):
        add_failure(
            failures,
            "remote_backup_state_missing",
            "remote backup success marker is missing or invalid",
        )
        return

    completed = parse_iso_datetime(
        state.get("completed_utc")
    )

    if completed is None:
        add_failure(
            failures,
            "remote_backup_timestamp_invalid",
            "remote backup success timestamp is invalid",
        )
        return

    age = utc_now() - completed

    metrics["remote_backup_completed_utc"] = completed.isoformat()
    metrics["remote_backup_age_minutes"] = round(
        age.total_seconds() / 60,
        1,
    )
    metrics["remote_backup_archive"] = state.get("archive")
    metrics["remote_backup_size"] = state.get("size")
    metrics["remote_backup_sha256"] = state.get("sha256")

    if not state.get("archive"):
        add_failure(
            failures,
            "remote_backup_archive_missing",
            "remote backup marker has no archive name",
        )

    sha256 = state.get("sha256")

    if (
        not isinstance(sha256, str)
        or len(sha256) != 64
    ):
        add_failure(
            failures,
            "remote_backup_checksum_invalid",
            "remote backup marker has an invalid SHA-256",
        )

    if age > MAX_REMOTE_BACKUP_AGE:
        add_failure(
            failures,
            "remote_backup_stale",
            "verified remote backup is stale: "
            f"{age.total_seconds() / 3600:.1f} hours old",
        )


def check_cron(
    failures: list[Failure],
    metrics: dict,
) -> None:
    result = subprocess.run(
        ["crontab", "-l"],
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        add_failure(
            failures,
            "crontab_unavailable",
            "cannot read user crontab",
        )
        return

    cron = result.stdout

    checks = {
        "collector": "wow-ah-tracker/run_collector.py" in cron,
        "procurement": "procurement_alerts.py --scheduled" in cron,
        "healthcheck": "wow-ah-tracker/healthcheck.py" in cron,
        "remote_backup": "backup_catchup.sh" in cron or "remote_backup_wow.sh" in cron,
    }

    for name, present in checks.items():
        metrics[f"cron_{name}"] = present

        if not present:
            add_failure(
                failures,
                f"cron_{name}_missing",
                f"{name.replace('_', ' ')} cron entry is missing",
            )


# Після Етапу 2b колектор ходить кожні 30 хв — 48 прогонів на добу.
# Поріг із запасом на перезавантаження, повільні цикли й разові збої.
MIN_CYCLES_24H = 36
MIN_REALM_COVERAGE = 0.9
# Дані Blizzard оновлюються щогодини. Якщо в реалму last_modified не рухається
# довше цього — його зріз застиг, хоч опитування «успішні» (304).
STALE_LAST_MODIFIED_HOURS = 4
# Скільки реалмів має застигнути, щоб це вважалось поламаним збором, а не
# тишею на окремому сервері.
MAX_STALE_REALM_SHARE = 0.3
# Нормальний прохід триває близько трьох хвилин. Понад 20 хвилин означає, що
# процес уже не завершив журнал запуску, а не просто працює повільніше.
MAX_RUNNING_COLLECTOR_MINUTES = 20


def check_continuity(
    failures: list[Failure],
    metrics: dict,
) -> None:
    """Чи ряд справді безперервний, а не просто свіжий у останній точці.

    Колектор ходить кожні 30 хвилин — за добу очікуємо 48 прогонів,
    поріг 36 лишає запас. Цикли беремо з `collector_runs`, покриття реалмів —
    з `fetch_state`, бо після Етапу 2a порожній цикл (усі 304) — це норма.
    Окремо ловимо застиглий `last_modified`: збір «живий», а дані стоять.
    """
    if not DB_PATH.is_file():
        return

    connection = None
    try:
        connection = sqlite3.connect(
            f"file:{DB_PATH}?mode=ro",
            uri=True,
            timeout=15,
        )

        # Цикли рахуємо з collector_runs, а НЕ з prices: при If-Modified-Since
        # цикл, де всі реалми віддали 304, легітимно не залишає жодного рядка.
        # Рахувати по prices означало б плутати «нема змін» із «збір стоїть».
        cycles = connection.execute(
            "SELECT COUNT(*) FROM collector_runs "
            "WHERE status='ok' AND started_utc > datetime('now', '-24 hours')"
        ).fetchone()[0]

        realms_seen = connection.execute(
            "SELECT COUNT(DISTINCT source) FROM fetch_state "
            "WHERE source NOT LIKE '%commodities' "
            "AND last_fetch_utc > datetime('now', '-24 hours')"
        ).fetchone()[0]

        realms_total = connection.execute(
            "SELECT COUNT(*) FROM realms"
        ).fetchone()[0]

        # Застиглий last_modified — головна нова пастка Етапу 2: опитування
        # успішні, 304 сипляться, а дані не оновлюються вже годинами.
        stale = connection.execute(
            "SELECT COUNT(*) FROM fetch_state "
            "WHERE source NOT LIKE '%commodities' "
            "AND (last_modified_utc IS NULL "
            "     OR last_modified_utc < datetime('now', ?))",
            (f'-{STALE_LAST_MODIFIED_HOURS} hours',)
        ).fetchone()[0]

        tracked = connection.execute(
            "SELECT COUNT(*) FROM fetch_state WHERE source NOT LIKE '%commodities'"
        ).fetchone()[0]

        rows_24h = connection.execute(
            "SELECT COUNT(*) FROM prices "
            "WHERE fetched_at > datetime('now', '-24 hours')"
        ).fetchone()[0]

        metrics["stale_realms"] = stale
        metrics["rows_written_24h"] = rows_24h

        if tracked and stale > tracked * MAX_STALE_REALM_SHARE:
            add_failure(
                failures,
                "stale_last_modified",
                f"{stale}/{tracked} realms have no fresh data for "
                f"{STALE_LAST_MODIFIED_HOURS}h (collection looks alive but is frozen)",
            )

        if tracked and rows_24h == 0:
            add_failure(
                failures,
                "zero_rows_24h",
                "no price rows written in 24h",
            )

        metrics["cycles_24h"] = cycles
        metrics["realms_seen_24h"] = realms_seen

        stuck_runs = connection.execute(
            "SELECT COUNT(*) FROM collector_runs "
            "WHERE status='running' "
            "AND started_utc < datetime('now', ?)",
            (f'-{MAX_RUNNING_COLLECTOR_MINUTES} minutes',),
        ).fetchone()[0]
        metrics["stuck_collector_runs"] = stuck_runs
        if stuck_runs:
            add_failure(
                failures,
                "collector_run_stuck",
                f"{stuck_runs} collector run(s) still marked running for over "
                f"{MAX_RUNNING_COLLECTOR_MINUTES} minutes",
            )

        latest_run = connection.execute(
            "SELECT status, started_utc FROM collector_runs "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if latest_run and latest_run[0] in {'failed', 'degraded'}:
            add_failure(
                failures,
                "collector_run_failed",
                f"latest collector run is {latest_run[0]} (started {latest_run[1]} UTC)",
            )

        # Поки історії прогонів менше доби (щойно ввімкнули облік або
        # перезапустили), судити про безперервність нема з чого — інакше
        # кожне ввімкнення саме себе оголошує збоєм.
        first_run = connection.execute(
            "SELECT MIN(started_utc) FROM collector_runs"
        ).fetchone()[0]

        history_ready = bool(connection.execute(
            "SELECT 1 FROM collector_runs "
            "WHERE started_utc <= datetime('now', '-24 hours') LIMIT 1"
        ).fetchone())

        metrics["runs_history_since"] = first_run

        if history_ready and cycles < MIN_CYCLES_24H:
            add_failure(
                failures,
                "collection_gap",
                f"only {cycles} collection cycles in 24h "
                f"(expected >= {MIN_CYCLES_24H})",
            )

        if realms_total and realms_seen < realms_total * MIN_REALM_COVERAGE:
            add_failure(
                failures,
                "realm_coverage",
                f"only {realms_seen}/{realms_total} realms collected in 24h",
            )

    except sqlite3.Error as exc:
        add_failure(
            failures,
            "continuity_check_failed",
            f"continuity check failed: {exc}",
        )
    finally:
        if connection is not None:
            connection.close()


def main() -> int:
    now = utc_now()

    failures: list[Failure] = []
    metrics: dict = {}

    expected_depth_items, expected_groups = (
        expected_procurement_counts()
    )

    metrics["expected_depth_items"] = expected_depth_items
    metrics["expected_region_groups"] = expected_groups

    check_required_files(failures, metrics)
    check_service(failures, metrics)
    check_api(failures, metrics)

    check_database(
        failures,
        metrics,
        expected_depth_items,
    )

    check_procurement_state(
        failures,
        metrics,
        expected_groups,
    )

    check_continuity(failures, metrics)

    check_remote_backup(failures, metrics)
    check_cron(failures, metrics)

    state = load_state()

    previous_status = state.get("status")
    previous_codes = sorted(
        state.get("failure_codes", [])
    )

    previous_alert = parse_iso_datetime(
        state.get("last_alert_utc")
    )

    current_codes = sorted(
        code
        for code, _ in failures
    )

    current_status = (
        "failed"
        if failures
        else "ok"
    )

    details = "\n".join(
        message
        for _, message in failures
    )

    if failures:
        repeat_due = (
            previous_alert is None
            or now - previous_alert >= REPEAT_ALERT_AFTER
        )

        should_alert = (
            previous_status != "failed"
            or previous_codes != current_codes
            or repeat_due
        )

        if should_alert:
            escaped_details = html.escape(details)

            send_message(
                "🔴 <b>WoW AH Tracker health failure</b>\n"
                f"<code>{escaped_details}</code>\n\n"
                f"Time: <code>"
                f"{now.strftime('%Y-%m-%d %H:%M UTC')}"
                f"</code>"
            )

            state["last_alert_utc"] = now.isoformat()

        print("HEALTH FAILED")

        for _, failure in failures:
            print(" -", failure)

    else:
        if previous_status == "failed":
            send_message(
                "🟢 <b>WoW AH Tracker recovered</b>\n"
                "Service, API, database, commodity depth, "
                "scheduler and procurement notifier are healthy.\n\n"
                f"Time: <code>"
                f"{now.strftime('%Y-%m-%d %H:%M UTC')}"
                f"</code>"
            )

        depth = metrics.get("commodity_depth", {})

        print(
            "HEALTH OK | "
            f"service={metrics.get('service')} | "
            f"api={metrics.get('api_http')} | "
            f"realms={metrics.get('api_realms')} | "
            f"db_age={metrics.get('database_age_minutes')} min | "
            f"depth_eu={depth.get('eu', {}).get('age_minutes')} min | "
            f"depth_us={depth.get('us', {}).get('age_minutes')} min | "
            f"procurement_state="
            f"{metrics.get('procurement_state_age_minutes')} min | "
            f"remote_backup="
            f"{metrics.get('remote_backup_age_minutes')} min | "
            f"sqlite={metrics.get('sqlite_quick_check')}"
        )

    state.update(
        {
            "status": current_status,
            "failure_codes": current_codes,
            "details": details,
            "last_check_utc": now.isoformat(),
            "metrics": metrics,
        }
    )

    save_state(state)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
