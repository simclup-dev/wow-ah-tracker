"""Telegram-бот трекера: собівартість (8.3) + нагадування (8.1, 8.2).

Вебхука на боті немає — polling нікому не заважає. **Другий екземпляр запускати
не можна**: два getUpdates на один токен крадуть апдейти один в одного.

Ідентифікатор реагента всюди один і той самий — ключ рецепта (`alloy`, `gemdust`)
плюс ранг: і в списку, і в кнопці, і в тому, що можна набрати руками
(`alloy r2 190`). Один словник для очей і для рук.

Розклад нагадувань — `bot_schedule.py` (чисті функції, тестуються окремо).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv

import alert_policy
import bot_schedule as sched
import cost_basis

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / '.env')

BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
CHAT_ID = str(os.getenv('TELEGRAM_CHAT_ID') or '')
API = f'https://api.telegram.org/bot{BOT_TOKEN}'
STATE_PATH = BASE_DIR / 'bot_state.json'
TARGETS_PATH = BASE_DIR / 'procurement_targets.json'
REGIONS = ('us', 'eu')
FLAG = {'us': '🇺🇸 US', 'eu': '🇪🇺 EU'}
# Обсяг для реагентів без цілі в procurement_targets.json.
# власник 2026-08-06: «біля 100 їх треба, +-, може до 150».
DEFAULT_QTY = 150
# Вікна дна для /floor. 3 дні — поточний тиждень без старих викидів,
# 14 — ширший контекст (як було). Вибір зберігається в bot_state.json.
FLOOR_WINDOWS = (3, cost_basis.HISTORICAL_FLOOR_DAYS)

_lock = threading.Lock()


# ---------- стан ----------

def load_state():
    try:
        return json.loads(STATE_PATH.read_text(encoding='utf-8'))
    except Exception:
        return {}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')


def update_state(**changes):
    with _lock:
        state = load_state()
        state.update(changes)
        save_state(state)
        return state


def api(method, **payload):
    try:
        return requests.post(f'{API}/{method}', json=payload, timeout=35).json()
    except Exception as exc:
        print(f'telegram {method} error: {exc}', flush=True)
        return {}


def say(text, keyboard=None):
    payload = {'chat_id': CHAT_ID, 'text': text, 'parse_mode': 'HTML'}
    if keyboard:
        payload['reply_markup'] = {'inline_keyboard': keyboard}
    return api('sendMessage', **payload)


def short_rank(rank, has_quality=True):
    """Порожньо для реагентів без якості: у них один item-ID, «r2» ввело б в оману."""
    if not has_quality:
        return ''
    return 'r1' if rank == 'rank1' else 'r2'


def label(row_or_offer):
    rank = short_rank(row_or_offer['rank'], row_or_offer.get('has_quality', True))
    return f"{row_or_offer['key']} {rank}".strip()


# ---------- ціни ----------

def target_quantities():
    out = {}
    for row in (cost_basis._load(TARGETS_PATH, []) or []):
        if row.get('item_id'):
            out[row['item_id']] = row.get('target_qty') or 1
    return out


def price_lines(region):
    """Ринок проти нашої собівартості. Спершу те, де ринок ДЕШЕВШИЙ — це нагода."""
    catalog = cost_basis.reagent_catalog()
    targets = target_quantities()
    basis = (cost_basis._load(cost_basis.RECIPES_PATH, {}) or {}).get('reagents', {})
    rows = []
    for (key, rank), info in catalog.items():
        qty = targets.get(info['id']) or DEFAULT_QTY
        vwap = cost_basis.market_vwap(info['id'], region, qty)
        if not vwap or not vwap['vwap']:
            continue
        market = round(vwap['vwap'] / 10000)
        rank_value = (basis.get(key) or {}).get(rank)
        # {"eu": N, "us": N} — своя ціна за РЕГІОН, а не спільна: EU і US
        # тримають різні ринки (hide 07.08 ЄС ~3600з проти US ~2300з), інакше
        # порівняння з чужим регіоном дає фальшивий "стрибок" ціни.
        current = rank_value.get(region) if isinstance(rank_value, dict) else rank_value
        rows.append({
            'key': key, 'rank': rank, 'item_id': info['id'], 'name': info['name'],
            'qty': qty, 'unit_price': int(vwap['vwap']), 'market': market,
            'current': current, 'missing': vwap['missing'], 'timestamp': vwap['timestamp'],
            'bought': vwap['bought'], 'capped': vwap.get('capped'),
            'cap_price': vwap.get('cap_price'),
            'delta': (market - current) if current else None,
            'has_quality': info.get('has_quality', True),
        })
    rows.sort(key=lambda r: (r['delta'] if r['delta'] is not None else 0))
    return rows


def send_price_menu(region=None):
    state = load_state()
    region = region or state.get('region') or 'us'
    rows = price_lines(region)
    if not rows:
        say(f'{FLAG[region]}: драбин ще немає.')
        return

    cheaper = [r for r in rows if r['delta'] is not None and r['delta'] < 0]
    dearer = [r for r in rows if r['delta'] is not None and r['delta'] > 0]
    rest = [r for r in rows if r['delta'] in (None, 0)]

    def line(r):
        mark = ''
        if r['delta']:
            mark = f" {'▼' if r['delta'] < 0 else '▲'}{abs(r['delta'])}"
        short = ''
        if r['missing']:
            short = f" · <i>лише {r['bought']}/{r['qty']}</i>"
            # Дефіцит і обрив ринку — різні речі: у першому випадку лотів мало,
            # у другому вони є, але за цінами, які ми не платимо.
            if r.get('capped'):
                short += f" <i>(вище {round(r['cap_price'] / 10000)}з не беремо)</i>"
        return f"<code>{label(r)}</code> {r['market']}з{mark}{short}"

    parts = [f"{FLAG[region]} · зріз {rows[0]['timestamp'][11:16]} UTC · ціна за одиницю "
             f"на потрібний обсяг"]
    if cheaper:
        parts.append('\n<b>дешевше за нашу</b>\n' + '\n'.join(line(r) for r in cheaper))
    if dearer:
        parts.append('\n<b>дорожче</b>\n' + '\n'.join(line(r) for r in dearer))
    if rest:
        parts.append('\n<b>без нашої ціни</b>\n' + '\n'.join(line(r) for r in rest))

    offers = {f"{r['key']}|{r['rank']}": {
        'item_id': r['item_id'], 'region': region, 'qty': r['qty'],
        'bought': r['bought'], 'capped': r.get('capped'),
        'unit_price': r['unit_price'], 'name': r['name'], 'current': r['current'],
        'timestamp': r['timestamp'], 'has_quality': r['has_quality'], 'key': r['key'],
        'rank': r['rank'],
    } for r in rows}
    update_state(region=region, offers=offers)

    other = 'eu' if region == 'us' else 'us'
    keyboard = [
        [{'text': FLAG[other], 'callback_data': f'region|{other}'},
         {'text': '🔄 Оновити', 'callback_data': f'region|{region}'}],
        [{'text': f'✅ Зафіксувати всі за {region.upper()}', 'callback_data': 'fixall|'}],
        [{'text': '🎯 Один реагент', 'callback_data': 'pick|'}],
    ]
    # Ціна залежить від обсягу, тому обсяг не має бути невидимим.
    custom = sorted({r['qty'] for r in rows if r['qty'] != DEFAULT_QTY})
    note = f"обсяг {DEFAULT_QTY} шт" + (f", де є ціль — своя ({', '.join(map(str, custom))})" if custom else '')
    say('\n'.join(parts) + f'\n\n<i>{note}</i>\nСвоя ціна: <code>alloy r2 190</code>', keyboard)


def days_word(days):
    """«3 дні», але «14 днів» — вікно тепер змінне, тож форма теж."""
    return f"{days} " + ('дні' if days % 10 in (2, 3, 4) and days // 10 != 1 else 'днів')


def floor_window(state=None, days=None):
    """Вікно дна: явний вибір → збережений у стані → дефолт модуля."""
    if days in FLOOR_WINDOWS:
        return days
    saved = (load_state() if state is None else state).get('floor_days')
    return saved if saved in FLOOR_WINDOWS else cost_basis.HISTORICAL_FLOOR_DAYS


def floor_lines(region, days=None):
    """Мінімум за `days` днів (виконуваний на цільовий обсяг) проти зараз.

    Той самий обсяг, що й /prices — сирий мінімум одиниці ловить одноразові
    викиди глибини (хтось на кілька хвилин ламає й переставляє), тому рахунок
    завжди на обсяг, а не на найдешевший лот. Спершу те, де зараз найближче
    до свого мінімуму — це найкраща нагода.
    """
    days = days if days in FLOOR_WINDOWS else cost_basis.HISTORICAL_FLOOR_DAYS
    catalog = cost_basis.reagent_catalog()
    targets = target_quantities()
    rows = []
    for (key, rank), info in catalog.items():
        qty = targets.get(info['id']) or DEFAULT_QTY
        now = cost_basis.market_vwap(info['id'], region, qty)
        if not now or not now['vwap'] or now['missing']:
            continue  # обсяг зараз не набирається під капом — порівнювати нема з чим
        floor = cost_basis.historical_floor(info['id'], region, qty, days=days)
        rows.append({
            'key': key, 'rank': rank, 'item_id': info['id'], 'name': info['name'],
            'qty': qty, 'now': round(now['vwap'] / 10000),
            'floor': round(floor['vwap'] / 10000) if floor else None,
            'floor_ts': floor['timestamp'] if floor else None,
            'delta': round(now['vwap'] / 10000) - round(floor['vwap'] / 10000) if floor else None,
            'has_quality': info.get('has_quality', True),
        })
    rows.sort(key=lambda r: (r['delta'] if r['delta'] is not None else 10**9))
    return rows


def send_floor_menu(region=None, days=None):
    state = load_state()
    region = region or state.get('floor_region') or 'us'
    days = floor_window(state, days)
    rows = floor_lines(region, days)
    if not rows:
        say(f'{FLAG[region]}: даних ще немає.')
        return

    def line(r):
        if r['floor'] is None:
            return f"<code>{label(r)}</code> {r['now']}з · <i>за {days}д обсяг не набирався</i>"
        mark = f" (+{r['delta']})" if r['delta'] else " (на дні)"
        return f"<code>{label(r)}</code> {r['now']}з · дно {r['floor']}з{mark}"

    parts = [f"{FLAG[region]} · дно за {days_word(days)} на цільовий обсяг\n"
             + '\n'.join(line(r) for r in rows)]

    update_state(floor_region=region, floor_days=days)
    other = 'eu' if region == 'us' else 'us'
    # Активне вікно помічене галочкою — інакше з двох кнопок не видно, що саме
    # зараз на екрані, а число в заголовку легко пропустити.
    keyboard = [[{'text': ('✅ ' if d == days else '') + f'{d}д',
                  'callback_data': f'floordays|{d}'} for d in FLOOR_WINDOWS],
                [{'text': FLAG[other], 'callback_data': f'floorregion|{other}'},
                 {'text': '🔄 Оновити', 'callback_data': f'floorregion|{region}'}]]
    say('\n'.join(parts), keyboard)


def send_picker():
    offers = load_state().get('offers') or {}
    if not offers:
        say('Спершу /prices.')
        return
    keys = sorted(offers)
    rows, row = [], []
    for token in keys:
        row.append({'text': label(offers[token]), 'callback_data': f'fix|{token}'})
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    say('Що фіксуємо за ринком?', rows)


def apply_fix(token, unit_price=None, source='button'):
    offer = (load_state().get('offers') or {}).get(token)
    if not offer:
        return None
    key, rank = token.split('|', 1)
    price = int(unit_price if unit_price is not None else offer['unit_price'])
    # Пишемо обсяг, який ринок реально дає під капом, а не цільовий: факт
    # закупівлі має збігатися з тим, що можна купити за цією ціною.
    bought = offer.get('bought') or offer['qty']
    quantity = offer['qty'] if unit_price is not None else bought
    cost_basis.record_purchase(key, rank, offer['item_id'], offer['region'],
                               quantity=quantity, unit_price=price, source=source)
    return {'key': key, 'rank': rank, 'gold': round(price / 10000),
            'was': offer['current'], 'qty': offer['qty'],
            'region': offer['region'], 'name': offer['name'],
            'has_quality': offer.get('has_quality', True)}


def fix_report(done, source):
    """Підтвердження мусить казати ЩО, ДЕ і ЗВІДКИ ціна — інакше запис
    неможливо перевірити очима, а собівартість править алерти."""
    was = f"{done['was']} → " if done['was'] else ''
    origin = 'ринок' if source == 'button' else 'вручну'
    return (f"✅ <b>{label(done)}</b> · {FLAG[done['region']]}\n"
            f"{done['name']}\n"
            f"собівартість {was}<b>{done['gold']} з</b> за одиницю ({origin})\n"
            f"обсяг розрахунку: {done['qty']} шт")


# ---------- нагадування ----------

def now_local():
    return datetime.now(sched.TZ)


def press_repost(moment=None):
    moment = moment or now_local()
    due = sched.repost_due_at(moment)
    update_state(repost_due=due.isoformat())
    return due


def mark_craft(status, moment=None):
    moment = moment or now_local()
    key = moment.strftime('%Y-%m-%d')
    with _lock:
        state = load_state()
        days = state.setdefault('craft_days', {})
        day = days.setdefault(key, {})
        day['status'] = status
        if status == 'pending':
            day['next_nudge'] = sched.next_nudge_at(moment, snoozed=True).isoformat()
        else:
            day.pop('next_nudge', None)
        save_state(state)


def bump_craft_nudge(moment):
    key = moment.strftime('%Y-%m-%d')
    with _lock:
        state = load_state()
        day = state.setdefault('craft_days', {}).setdefault(key, {})
        day.setdefault('status', 'pending')
        day['next_nudge'] = sched.next_nudge_at(moment).isoformat()
        save_state(state)


def send_repost_ping():
    say('🔁 Минуло 4 години — час переставлятись.',
        [[{'text': 'Переставився (+4 год)', 'callback_data': 'repost|'}]])


def send_craft_ping(moment):
    label = sched.craft_label(moment)
    say(f'🔨 <b>{moment.strftime("%A")}</b> — {label}.',
        [[{'text': 'Почав', 'callback_data': 'craft|started'},
          {'text': 'Зроблено', 'callback_data': 'craft|done'},
          {'text': 'Через годину', 'callback_data': 'craft|snooze'}]])


def scheduler_loop():
    while True:
        try:
            moment = now_local()
            actions = sched.due_actions(moment, load_state())
            if 'repost' in actions:
                update_state(repost_due=None)
                send_repost_ping()
            if 'craft' in actions and not alert_policy.blocked('craft'):
                bump_craft_nudge(moment)
                send_craft_ping(moment)
        except Exception as exc:
            print(f'scheduler error: {exc}', flush=True)
        time.sleep(30)


# ---------- обробники ----------

def handle_callback(cb):
    if str(cb.get('from', {}).get('id')) != CHAT_ID:
        return
    api('answerCallbackQuery', callback_query_id=cb['id'])
    action, _, arg = (cb.get('data') or '').partition('|')

    if action == 'region':
        send_price_menu(arg if arg in REGIONS else None)

    elif action == 'floorregion':
        send_floor_menu(arg if arg in REGIONS else None)

    elif action == 'floordays':
        send_floor_menu(days=int(arg) if arg.isdigit() else None)

    elif action == 'pick':
        send_picker()

    elif action == 'fix':
        done = apply_fix(arg)
        say(fix_report(done, 'button') if done else '⚠️ Ціни застаріли — /prices ще раз.')

    elif action == 'fixall':
        offers = load_state().get('offers') or {}
        region = (next(iter(offers.values()), {}) or {}).get('region', '?')
        results = [r for r in (apply_fix(t) for t in sorted(offers)) if r]
        if not results:
            say('⚠️ Ціни застаріли — /prices ще раз.')
            return
        moved = sorted([r for r in results if r['was']],
                       key=lambda r: -abs(r['gold'] - r['was']))[:3]
        detail = ', '.join(f"{label(r)} {r['was']}→{r['gold']}" for r in moved)
        say(f"✅ Зафіксовано <b>{len(results)}</b> позицій · {FLAG.get(region, region)}"
            + (f"\nнайбільші зміни: {detail}" if detail else ''))

    elif action == 'repost':
        due = press_repost()
        say(f"⏱ Нагадаю о <b>{due.strftime('%H:%M')}</b>.")

    elif action == 'craft':
        if arg == 'snooze':
            mark_craft('pending')
            say('⏱ Нагадаю за годину.')
        else:
            mark_craft(arg)
            say('✅ Прийнято, сьогодні більше не турбую.' if arg == 'started'
                else '✅ Записано: зроблено.')


HELP = ('<b>Собівартість</b>\n'
        '/prices — ринок проти нашої собівартості, кнопки фіксації\n'
        '/basis — що зараз вважається собівартістю\n'
        f'/floor — дно на цільовий обсяг проти зараз; вікно {FLOOR_WINDOWS[0]}/{FLOOR_WINDOWS[1]} днів\n'
        f'   перемикається кнопкою (або <code>/floor {FLOOR_WINDOWS[0]}</code>)\n'
        '<code>alloy r2 190</code> — вписати свою ціну\n\n'
        '<b>Нагадування</b>\n'
        '/repost — переставився, нагадай через 4 години\n'
        '/status — що заплановано\n'
        'Пн, Ср, Пт з 09:00 — нагадування про докрафт. Тиша 01:00–09:00.')


def handle_text(message):
    if str(message.get('chat', {}).get('id')) != CHAT_ID:
        return
    text = (message.get('text') or '').strip()
    low = text.lower()

    if low.startswith(('/start', '/help')):
        say(HELP)

    elif low.startswith(('/prices', '/ціни')):
        send_price_menu()

    elif low.startswith(('/floor', '/дно')):
        arg = low.split()[1] if len(low.split()) > 1 else ''
        if arg and (not arg.isdigit() or int(arg) not in FLOOR_WINDOWS):
            say('Вікно дна — ' + ' або '.join(f'{d}д' for d in FLOOR_WINDOWS)
                + ' (кнопки під списком).')
            return
        send_floor_menu(days=int(arg) if arg else None)

    elif low.startswith(('/basis', '/собівартість')):
        snap = cost_basis.latest_snapshot()
        if not snap:
            say('Знімків собівартості ще немає.')
            return

        def is_nonzero(val):
            return any(val.values()) if isinstance(val, dict) else bool(val)

        def fmt_rank(rk, val, multi_rank):
            # {"eu": N, "us": N} — регіони різні (див. price_lines); старий
            # скаляр (fixture/до-міграційні знімки) лишається як був.
            if isinstance(val, dict):
                per_region = ' / '.join(
                    f"{FLAG.get(reg, reg)}{v}" for reg, v in sorted(val.items()) if v)
                if not per_region:
                    return ''
                return f"{short_rank(rk, multi_rank)} {per_region}".strip()
            return f"{short_rank(rk, multi_rank)} {val}".strip() if val else ''

        body = '\n'.join(
            f"<code>{k}</code> " + ' / '.join(
                part for rk, v in sorted(vals.items())
                if (part := fmt_rank(rk, v, sum(is_nonzero(x) for x in vals.values()) > 1)))
            for k, vals in sorted(snap['reagents'].items()))
        say(f"<b>Собівартість</b> від {snap['taken_utc'][:16]} UTC · {snap['source']}\n\n{body}")

    elif low.startswith(('/repost', '/переставив')):
        due = press_repost()
        say(f"⏱ Нагадаю о <b>{due.strftime('%H:%M')}</b>.")

    elif low.startswith('/status'):
        state = load_state()
        due = state.get('repost_due')
        moment = now_local()
        day = (state.get('craft_days') or {}).get(moment.strftime('%Y-%m-%d'), {})
        label = sched.craft_label(moment)
        say('⏱ Перевиставлення: '
            + (datetime.fromisoformat(due).strftime('%H:%M') if due else 'таймер не заведено')
            + '\n🔨 Сьогодні: ' + (f"{label} — {day.get('status', 'ще не починали')}"
                                   if label else 'не день докрафту'))

    else:
        parts = text.split()
        if len(parts) == 3 and parts[2].replace('.', '', 1).isdigit():
            key, rank, price = parts[0], parts[1], float(parts[2])
            rank = 'rank1' if rank in ('r1', 'rank1') else 'rank2'
            done = apply_fix(f'{key}|{rank}', unit_price=int(price * 10000), source='manual')
            say(fix_report(done, 'manual') if done
                else '⚠️ Спершу /prices — звідти беруться обсяг і регіон.')


def main():
    if not BOT_TOKEN or not CHAT_ID:
        print('Немає TELEGRAM_BOT_TOKEN/CHAT_ID', flush=True)
        return 1

    cost_basis.init_cost_tables()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    offset = load_state().get('offset', 0)
    print('Бот запущено', flush=True)

    while True:
        try:
            resp = requests.get(f'{API}/getUpdates',
                                params={'offset': offset, 'timeout': 30},
                                timeout=40).json()
        except Exception as exc:
            print(f'getUpdates error: {exc}', flush=True)
            time.sleep(5)
            continue

        for update in resp.get('result', []):
            offset = update['update_id'] + 1
            update_state(offset=offset)
            try:
                if 'callback_query' in update:
                    handle_callback(update['callback_query'])
                elif 'message' in update:
                    handle_text(update['message'])
            except Exception as exc:
                print(f'handler error: {exc}', flush=True)


if __name__ == '__main__':
    sys.exit(main() or 0)
