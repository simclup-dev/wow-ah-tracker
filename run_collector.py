#!/usr/bin/env python3

from __future__ import annotations

import fcntl
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
PYTHON = BASE_DIR / "venv" / "bin" / "python"
COLLECTOR = BASE_DIR / "collector.py"
PROCUREMENT_ALERTS = BASE_DIR / "procurement_alerts.py"
RESTOCK_ALERTS = BASE_DIR / "restock_alerts.py"
DB_PATH = BASE_DIR / "ah_data.db"
LOG_PATH = BASE_DIR / "collector.log"
LOCK_PATH = BASE_DIR / ".collector.lock"


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def append_log(message: str) -> None:
    with LOG_PATH.open("a", encoding="utf-8") as log:
        log.write(f"{message}\n")


def send_failure_alert(title: str, exit_code: int, details: str = "") -> None:
    try:
        sys.path.insert(0, str(BASE_DIR))
        from notifier import send_telegram

        text = (
            f"🔴 <b>{title}</b>\n"
            f"Host: <code>{socket.gethostname()}</code>\n"
            f"Time: <code>{now()}</code>\n"
            f"Exit code: <code>{exit_code}</code>"
        )

        if details:
            text += f"\nDetails: <code>{details[:500]}</code>"

        send_telegram(text, 'infra')

    except Exception as exc:
        append_log(
            f"[{now()}] Не вдалося надіслати failure alert: {exc}"
        )


def run_process(arguments: list[str], label: str) -> int:
    with LOG_PATH.open("a", encoding="utf-8") as log:
        result = subprocess.run(
            arguments,
            cwd=BASE_DIR,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )

    append_log(
        f"[{now()}] {label}: exit={result.returncode}"
    )

    return result.returncode


def run_procurement_alerts(*args: str) -> int:
    mode = "opportunities" if not args else " ".join(args)

    exit_code = run_process(
        [
            str(PYTHON),
            "-u",
            str(PROCUREMENT_ALERTS),
            *args,
        ],
        f"Procurement notifier {mode}",
    )

    if exit_code != 0:
        send_failure_alert(
            "GoldOps procurement notifier failed",
            exit_code,
            f"mode={mode}",
        )

    return exit_code


def run_restock_alerts() -> int:
    exit_code = run_process(
        [
            str(PYTHON),
            "-u",
            str(RESTOCK_ALERTS),
        ],
        "Restock notifier",
    )

    if exit_code != 0:
        send_failure_alert(
            "GoldOps restock notifier failed",
            exit_code,
        )

    return exit_code


def self_check() -> int:
    required = [
        PYTHON,
        COLLECTOR,
        PROCUREMENT_ALERTS,
        RESTOCK_ALERTS,
        DB_PATH,
    ]

    missing = [
        str(path)
        for path in required
        if not path.exists()
    ]

    if missing:
        print("Відсутні файли:")
        for path in missing:
            print(" -", path)
        return 1

    conn = sqlite3.connect(
        f"file:{DB_PATH}?mode=ro",
        uri=True,
    )

    result = conn.execute(
        "PRAGMA quick_check"
    ).fetchone()[0]

    conn.close()

    print("Python:", PYTHON)
    print("Collector:", COLLECTOR)
    print("Procurement alerts:", PROCUREMENT_ALERTS)
    print("Database:", DB_PATH)
    print("SQLite quick_check:", result)

    return 0 if result == "ok" else 1


def main() -> int:
    if "--check" in sys.argv:
        return self_check()

    LOCK_PATH.touch(mode=0o600, exist_ok=True)

    with LOCK_PATH.open("r+") as lock:
        try:
            fcntl.flock(
                lock.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )

        except BlockingIOError:
            append_log(
                f"[{now()}] Запуск пропущено: collector уже працює"
            )
            return 0

        # --collect-only: частий (кожні 30 хв) прохід лише за даними.
        # Алерти лишаються на рідкому повному прогоні, інакше підняття
        # частоти збору автоматично підняло б і частоту сповіщень.
        #
        # 03.09: пошук нагод закупівлі з цього правила ВИВЕДЕНО — він живе на
        # погодинному кроні (`procurement_alerts.py --scheduled`) з тієї самої
        # причини, що й restock: сигнал подієвий, кількість листів тримає
        # cooldown, а не такт. На тригодинному такті 47% вікон не мали
        # всередині жодної перевірки.
        #
        # Виняток — restock_alerts: дешева глибина реагента живе години, тож на
        # рідкому прогоні сигнал приходив би після закриття вікна. Частоту
        # сповіщень це не піднімає, бо сигнал подієвий: пише лише на переході
        # «обсяг не набирався → набирається», а не щоразу, коли ринок у нормі.
        collect_only = "--collect-only" in sys.argv

        append_log(
            f"\n=== Wrapper старт: {now()}"
            + (" [collect-only]" if collect_only else "")
            + " ==="
        )

        try:
            collector_args = [
                str(PYTHON),
                "-u",
                str(COLLECTOR),
            ]

            if collect_only:
                collector_args.append("--no-notify")

            collector_code = run_process(
                collector_args,
                "Collector",
            )

            if collector_code != 0:
                send_failure_alert(
                    "WoW AH Collector failed",
                    collector_code,
                )
                return collector_code

            if collect_only:
                restock_code = run_restock_alerts()

                append_log(
                    f"=== Wrapper завершення: {now()}, "
                    f"collector={collector_code}, "
                    f"restock={restock_code} [collect-only] ==="
                )

                return 0 if restock_code == 0 else 1

            # Окремого виклику пошуку нагод тут більше немає: з 03.09 його
            # робить сам --scheduled на погодинному кроні. Дублювати означало б
            # два прогони поспіль на тригодинній мітці без жодного виграшу.
            opportunity_code = 0
            scheduled_code = run_procurement_alerts(
                "--scheduled"
            )

            append_log(
                f"=== Wrapper завершення: {now()}, "
                f"collector={collector_code}, "
                f"opportunities={opportunity_code}, "
                f"scheduled={scheduled_code} ==="
            )

            if opportunity_code != 0 or scheduled_code != 0:
                return 1

            return 0

        except Exception as exc:
            append_log(
                f"[{now()}] Wrapper exception: {exc}"
            )

            send_failure_alert(
                "WoW AH Wrapper failed",
                1,
                str(exc),
            )

            return 1


if __name__ == "__main__":
    raise SystemExit(main())
