"""Сигнал «глибина повернулась» — Етап 8.4.

Задача з розмови 07.08.2026: дешева глибина реагента з'являється і зникає за
години, а не за дні. Замір того ж дня по lens rank2 US: 240 → 84 → 1231 → 63
одиниці за шість годин. Хтось вимітає дешеве й виставляє своє дорожче; це
аномалія, а не зсув ринку, і вона розсмоктується сама. Але поки вона триває,
купувати нічого, а коли глибина повертається — треба знати ОДРАЗУ, бо вікно
живе години.

Чому окремо від `procurement_alerts.py`: той шукає вигідну ціну і ходить на
рідкому повному прогоні раз на 3 години. Тут інша подія — не «стало дешевше»,
а «стало можливо взагалі». Вона мусить ходити на частому прогоні, інакше вікно
закриється раніше, ніж прийде лист.

Сигнал подієвий: пише лише на переході «обсяг не набирався → набирається».
Постійна доступність мовчить, інакше частий прогін перетворився б на спам —
саме те, чого уникає `--collect-only`.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bot_schedule as sched
import cost_basis

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'ah_data.db'
TARGETS_PATH = BASE_DIR / 'procurement_targets.json'
STATE_PATH = BASE_DIR / 'restock_state.json'

# Захист від тремтіння: якщо глибина то з'являється, то зникає навколо самої
# цілі, повторний лист про ту саму позицію не піде раніше ніж через стільки.
COOLDOWN_HOURS = 3
# Скільки днів беремо, щоб показати «а скільки це коштує зазвичай». Число не
# впливає на рішення слати чи ні — лише на контекст у листі.
TYPICAL_DAYS = 7


def _load(path, default):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except Exception:
        return default


def decide(now, position, previous, cooldown_hours=COOLDOWN_HOURS):
    """Чиста логіка одного рядка: (слати?, новий стан).

    `position` — {'available': bool}, `previous` — стан із файлу.
    Ніч не «з'їдає» подію: якщо вікно відкрилось о 03:00 і на ранок ще
    відкрите, лист піде о 09:00. Якщо до ранку закрилось — не піде взагалі,
    бо купувати вже нічого. Тому прапорець зберігається, а не витрачається.
    """
    state = dict(previous or {})
    seen_deficit = bool(state.get('deficit_seen'))

    if not position['available']:
        state['deficit_seen'] = True
        state['last_state'] = 'deficit'
        return False, state

    state['last_state'] = 'ok'
    if not seen_deficit:
        return False, state

    if sched.in_quiet_hours(now.astimezone(sched.TZ)):
        return False, state          # прапорець лишається — доб'є вранці

    last_alert = state.get('last_alert_at')
    if last_alert:
        gap = now - datetime.fromisoformat(last_alert)
        if gap < timedelta(hours=cooldown_hours):
            return False, state

    state['deficit_seen'] = False
    state['last_alert_at'] = now.isoformat()
    return True, state


def typical_floor(item_id, region, db_path=None, days=TYPICAL_DAYS):
    """Медіана найдешевшої ціни за `days` — контекст «а зазвичай почому»."""
    conn = sqlite3.connect(db_path or DB_PATH)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
    rows = conn.execute(
        'SELECT MIN(unit_price) FROM commodity_depth '
        'WHERE region=? AND item_id=? AND timestamp>=? GROUP BY timestamp',
        (region, item_id, since)
    ).fetchall()
    conn.close()
    values = [r[0] for r in rows if r[0]]
    return statistics.median(values) if values else None


def positions(db_path=None):
    """Цільові позиції з поточним станом ринку під капом закупівлі."""
    targets = {r['item_id']: r.get('target_qty')
               for r in (_load(TARGETS_PATH, []) or []) if r.get('item_id')}
    out = []
    for (key, rank), info in cost_basis.reagent_catalog().items():
        target = targets.get(info['id'])
        if not target:
            continue
        for region in ('us', 'eu'):
            vwap = cost_basis.market_vwap(info['id'], region, target, db_path)
            if not vwap or not vwap['vwap']:
                continue
            out.append({
                'token': f"{region}:{info['id']}",
                'key': key, 'rank': rank, 'region': region, 'name': info['name'],
                'item_id': info['id'], 'target': target,
                'available': vwap['missing'] == 0,
                'bought': vwap['bought'],
                'floor': vwap['floor_price'],
                'cap': vwap['cap_price'],
                'vwap': vwap['vwap'],
            })
    return out


def compose(rows, db_path=None):
    lines = ['🟢 <b>Глибина повернулась</b> — вікно живе години, не дні']
    for r in rows:
        rank = '' if not cost_basis.reagent_catalog().get(
            (r['key'], r['rank']), {}).get('has_quality', True) else (
            ' r1' if r['rank'] == 'rank1' else ' r2')
        typical = typical_floor(r['item_id'], r['region'], db_path)
        # Саме «медіана за 7 днів», а не «нормальна ціна»: у вибірку
        # входить і сама аномалія, і історія глибини поки коротка.
        context = f" · мед. {TYPICAL_DAYS}д {round(typical / 10000)}з" if typical else ''
        lines.append(
            f"<code>{r['key']}{rank}</code> {r['region'].upper()} · "
            f"{r['target']} шт по {round(r['vwap'] / 10000)}з"
            f" (низ {round(r['floor'] / 10000)}з{context})"
        )
    return '\n'.join(lines)


def run(now=None, db_path=None, send=None):
    # Як і в procurement: гасимо ДО зміни стану, інакше нічний перехід
    # «обсяг набрався» згорить непоміченим. Тести передають `send` явно й
    # політику не чіпають.
    if send is None:
        import alert_policy
        reason = alert_policy.blocked('restock')
        if reason:
            print(f'Сигнал глибини: пропущено — {reason}')
            return []

    now = now or datetime.now(timezone.utc)
    state = _load(STATE_PATH, {}) or {}
    fire = []
    for position in positions(db_path):
        alert, new_state = decide(now, position, state.get(position['token']))
        state[position['token']] = new_state
        if alert:
            fire.append(position)

    if fire:
        text = compose(fire, db_path)
        if send is None:
            from notifier import send_telegram
            send_telegram(text, 'restock')
        else:
            send(text)

    STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False),
                          encoding='utf-8')
    return fire


if __name__ == '__main__':
    fired = run()
    print(f'сигналів надіслано: {len(fired)}' if fired else 'без змін')
    sys.exit(0)
