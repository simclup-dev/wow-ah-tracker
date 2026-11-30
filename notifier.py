from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
import os
import json
import sqlite3
import requests
from datetime import datetime, timezone
from dotenv import load_dotenv

import alert_policy

load_dotenv(BASE_DIR / '.env')

BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')
DB_PATH = BASE_DIR / 'ah_data.db'
STATE_PATH = BASE_DIR / 'notifier_state.json'


def send_telegram(text, channel='infra'):
    """Остання застава перед мережею: політика каналів і нічна тиша.

    Гейт стоїть і тут, і на вході кожного скрипта. Тут — щоб нове місце
    відправки не протекло повз політику; там — щоб нічний виклик не витратив
    подію (перехід), яку ніхто не побачить.
    """
    if not BOT_TOKEN or not CHAT_ID:
        return
    reason = alert_policy.blocked(channel)
    if reason:
        print(f'Не надіслано ({channel}): {reason}')
        return
    try:
        requests.post(
            f'https://api.telegram.org/bot{BOT_TOKEN}/sendMessage',
            json={'chat_id': CHAT_ID, 'text': text, 'parse_mode': 'HTML'},
            timeout=10
        )
    except Exception as e:
        print(f"Telegram error: {e}")


def load_state():
    """Завантажує останній відправлений стан per realm."""
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_PATH, 'w') as f:
        json.dump(state, f, indent=2)


def get_passing_count(conn, realm_id, min_prices, item_ids, timestamp=None):
    """Останній зріз реалму.

    До Етапу 2a timestamp був спільним для всього циклу, тож його передавали
    ззовні. Тепер це час ПОДІЇ і в кожного реалму він свій — беремо максимум
    по самому реалму. Передати timestamp явно все ще можна (тести).
    """
    if timestamp is None:
        timestamp = conn.execute(
            'SELECT MAX(timestamp) FROM prices WHERE realm_id=?', (realm_id,)
        ).fetchone()[0]
        if timestamp is None:
            return 0
    rows = conn.execute(
        'SELECT item_id, min_price FROM prices WHERE realm_id=? AND timestamp=?',
        (realm_id, timestamp)
    ).fetchall()
    price_map = {row[0]: row[1] for row in rows}
    passing = 0
    for iid in item_ids:
        mp = min_prices.get(iid, {})
        row_price = price_map.get(iid)
        if row_price and row_price // 10000 >= mp.get('min_price', 0):
            passing += 1
    return passing


def check_and_notify(min_prices_by_region, item_ids, threshold, current_timestamp=None):
    """`min_prices_by_region` = {'eu': {...}, 'us': {...}}.

    Собівартість реагентів EU і US відрізняється в рази (hide 07.08 ЄС ~3600з
    проти US ~2300з), тому поріг passing для реалму мусить брати ціни ЙОГО
    регіону — спільний `min_prices` на всі реалми давав фальшивий поріг для
    одного з двох регіонів завжди.
    """
    conn = sqlite3.connect(DB_PATH)
    realms = conn.execute('SELECT id, name, region FROM realms').fetchall()

    # Завантажуємо останній стан (що вже було відправлено)
    state = load_state()
    new_state = dict(state)

    alerts = []

    for realm_id, realm_name, region in realms:
        min_prices = min_prices_by_region.get(region, {})
        current = get_passing_count(conn, realm_id, min_prices, item_ids, current_timestamp)
        if current == 0:
            continue  # реалм без даних — пропускаємо

        key = f"{region}_{realm_id}"
        last_alerted = state.get(key)  # None якщо ще не алертили

        if last_alerted is None:
            # Перший запуск — запам'ятовуємо, не шлемо
            new_state[key] = current
            continue

        diff = current - last_alerted

        if abs(diff) >= threshold:
            direction = "⬆️ зріс" if diff > 0 else "⬇️ впав"
            emoji = "🟢" if diff > 0 else "🔴"
            alerts.append(
                f"{emoji} <b>{realm_name} {region.upper()}</b>\n"
                f"   Passing: було {last_alerted} → стало {current} ({direction} на {abs(diff)})"
            )
            new_state[key] = current  # оновлюємо базову точку тільки якщо відправили алерт

    conn.close()
    save_state(new_state)

    if alerts:
        header = f"🎮 <b>WoW AH Alert</b> | {datetime.now().strftime('%H:%M')}\n\n"
        batch = header
        for alert in alerts:
            if len(batch) + len(alert) + 2 > 4000:
                send_telegram(batch)
                batch = alert + "\n"
            else:
                batch += alert + "\n"
        if batch.strip():
            send_telegram(batch)
        print(f"Відправлено {len(alerts)} алертів")
    else:
        print("Алертів немає")
