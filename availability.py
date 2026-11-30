"""Етап 4 — скільки предметів реалм зараз дозволяє виставити.

Питання власника: «виставилось 10 замість 20 — коли їхати?»

TSM не виставить предмет, чия ринкова ціна впала нижче нашої мінімалки
(собівартість + `profit_margin` із `settings.json`). Тому «доступність
реалму» — це кількість предметів, чия найдешевша ціна на цьому реалмі **вища**
за нашу мінімалку.

**Нічого не кешуємо.** Доступність повністю виводиться з `prices`, і окрема
таблиця стала б другим джерелом правди, яке розійдеться з першим — рівно те,
на чому проєкт уже горів двічі за два дні (VWAP у двох копіях, формула ціни у
двох копіях). Історія відкриттів рахується з тих самих сирих рядків.

⚠️ Вердикти цього модуля не мають сенсу до кінця серпня: безперервний ряд
почався 05.08.2026, а «норма» реалму рахується з його власної історії.
"""

from __future__ import annotations

import argparse
import collections
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pricing

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'ah_data.db'
RECIPES_PATH = BASE_DIR / 'recipes.json'
SETTINGS_PATH = BASE_DIR / 'settings.json'

# Професія = перший токен поля `group` у recipes.json ("lw hunter" -> lw).
# Назви на кшталт "bs lw tool set" означають набір для іншої професії, але
# крафтить його перша — саме вона визначає, чий це докрафт.
PROFESSIONS = ('bs', 'lw', 'tailor', 'engi', 'inscr', 'jc', 'ench')

# Мідяки на золото: у БД ціни в мідяках, у рецептах — у золоті.
GOLD = 10_000


def _load(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except Exception:
        return default


def min_prices(recipes=None, settings=None, region=None):
    """{item_id: мінімальна ціна виставлення} **у мідяках**.

    ⚠️ Ціни в `recipes.json` і `settings.json` — у золоті, а `prices.d1` і
    `prices.min_price` — у мідяках. Без переводу порівняння дає ~10 000×
    і кожен реалм виглядає повністю відкритим: перший прогін 07.08 показав
    37/37 на всіх 83 реалмах US, і це був фальшивий зелений, а не добрий ринок.

    `region` — обов'язково для собівартості реагентів (`reagents.<key>.<rank>`
    = `{"eu": N, "us": N}`, з 20.08.2026): без нього EU і US флор рахувався б
    з чужої ціни, і саме та помилка дала фальшивий "-1600 голд" на hide US.
    """
    recipes = recipes if recipes is not None else _load(RECIPES_PATH, {})
    settings = settings if settings is not None else _load(SETTINGS_PATH, {})
    margin = (settings or {}).get('profit_margin', 800)
    return {i: v['min_price'] * GOLD
            for i, v in pricing.calc_min_prices(recipes, margin, region=region).items()}


def professions(recipes=None):
    """{item_id: професія}."""
    recipes = recipes if recipes is not None else _load(RECIPES_PATH, {})
    out = {}
    for item in (recipes or {}).get('items', []):
        head = (item.get('group') or '').split(' ')[0]
        out[item['id']] = head if head in PROFESSIONS else 'other'
    return out


def aliases(region, db_path=None):
    """{інша назва зв'язаної групи: назва в `realms`}.

    Зв'язаний реалм — це група зі спільним аукціоном, а в `realms` лежить лише
    перша її назва. Без цієї мапи реалм, який у групі не перший, не знайти за
    власним іменем: Zangarmarsh (US) лежить під «Hellscream», Blackhand (EU)
    під «Echsenkessel», і обидва в маршруті.

    Порожньо, поки колектор не оновив список реалмів після 07.08 — це не
    привід падати, лише привід не знайти реалм, як було й раніше.
    """
    conn = sqlite3.connect(db_path or DB_PATH)
    try:
        rows = conn.execute(
            'SELECT n.name, r.name FROM realm_names n '
            'JOIN realms r ON r.id = n.realm_id AND r.region = n.region '
            'WHERE n.region = ?', (region,)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    return {alias: stored for alias, stored in rows if alias != stored}


def snapshot(region, db_path=None, at=None, recipes=None, settings=None):
    """Доступність кожного реалму регіону на найсвіжіший зріз (або на `at`).

    Повертає {реалм: {'open': n, 'total': n, 'by_prof': {...}, 'timestamp': ...}}
    """
    floors = min_prices(recipes, settings, region=region)
    prof = professions(recipes)
    conn = sqlite3.connect(db_path or DB_PATH)
    conn.row_factory = sqlite3.Row

    # Для кожної пари реалм+предмет беремо НАЙСВІЖІШИЙ рядок не пізніше `at`.
    # Реалми оновлюються не синхронно, тому спільного зрізу не існує —
    # порівнювати треба останнє відоме про кожен реалм.
    bound = at or '9999-12-31'
    rows = conn.execute(
        '''SELECT r.name AS realm, p.item_id, p.d1, p.min_price, p.timestamp
           FROM prices p
           JOIN realms r ON r.id = p.realm_id
           JOIN (SELECT realm_id, item_id, MAX(timestamp) AS ts
                 FROM prices WHERE timestamp <= ?
                 GROUP BY realm_id, item_id) last
             ON last.realm_id = p.realm_id AND last.item_id = p.item_id
            AND last.ts = p.timestamp
           WHERE r.region = ?''',
        (bound, region)
    ).fetchall()
    conn.close()

    out = collections.defaultdict(
        lambda: {'open': 0, 'total': 0, 'by_prof': collections.Counter(),
                 'closed_items': [], 'timestamp': None})
    for row in rows:
        floor = floors.get(row['item_id'])
        if not floor:
            continue
        # d1 — ціна найдешевшої одиниці; там, де драбини немає, лишається
        # min_price. Нуль означає «лотів немає», а не «ціна нульова»:
        # порожній ринок виставленню не заважає.
        market = row['d1'] or row['min_price'] or 0
        cell = out[row['realm']]
        cell['total'] += 1
        if market == 0 or market > floor:
            cell['open'] += 1
            cell['by_prof'][prof.get(row['item_id'], 'other')] += 1
        else:
            cell['closed_items'].append(row['item_id'])
        if not cell['timestamp'] or row['timestamp'] > cell['timestamp']:
            cell['timestamp'] = row['timestamp']

    return {k: {**v, 'by_prof': dict(v['by_prof'])} for k, v in out.items()}


def history(region, realm, hours=336, db_path=None, recipes=None, settings=None):
    """Ряд доступності реалму: [(timestamp, відкрито, усього)].

    Рахується з сирих `prices`, без проміжної таблиці.
    """
    floors = min_prices(recipes, settings, region=region)
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime('%Y-%m-%d %H:%M:%S')
    conn = sqlite3.connect(db_path or DB_PATH)
    rows = conn.execute(
        '''SELECT p.timestamp, p.item_id, p.d1, p.min_price
           FROM prices p JOIN realms r ON r.id = p.realm_id
           WHERE r.region = ? AND r.name = ? AND p.timestamp >= ?
           ORDER BY p.timestamp''',
        (region, realm, since)
    ).fetchall()
    conn.close()

    per_ts = collections.defaultdict(lambda: [0, 0])
    for timestamp, item_id, d1, min_price in rows:
        floor = floors.get(item_id)
        if not floor:
            continue
        market = d1 or min_price or 0
        per_ts[timestamp][1] += 1
        if market == 0 or market > floor:
            per_ts[timestamp][0] += 1
    return [(ts, v[0], v[1]) for ts, v in sorted(per_ts.items())]


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--region', default='us')
    ap.add_argument('--realm')
    ap.add_argument('--hours', type=int, default=336)
    ap.add_argument('--worst', type=int, default=12)
    ap.add_argument('--json', action='store_true',
                    help='вивантаження для UI: обидва регіони одним об єктом')
    args = ap.parse_args()

    if args.json:
        # Час зрізу віддаємо разом із даними: сторінка мусить могти сказати,
        # наскільки картинка свіжа, а не мовчки показувати вчорашнє.
        payload = {'generated_utc': datetime.now(timezone.utc)
                   .strftime('%Y-%m-%d %H:%M:%S'), 'regions': {}}
        for region in ('us', 'eu'):
            snap = snapshot(region)
            block = {
                realm: {'open': cell['open'], 'total': cell['total'],
                        'by_prof': cell['by_prof'], 'timestamp': cell['timestamp']}
                for realm, cell in snap.items()}
            # Дублюємо під іменами решти реалмів групи: аукціон один, тому
            # цифра однакова, а шукати її можуть за будь-яким із імен.
            for alias, stored in aliases(region).items():
                if stored in block and alias not in block:
                    block[alias] = {**block[stored], 'shared_with': stored}
            payload['regions'][region.upper()] = block
        print(json.dumps(payload, ensure_ascii=False))
        raise SystemExit(0)

    if args.realm:
        series = history(args.region, args.realm, args.hours)
        print(f'{args.realm} ({args.region.upper()}): зрізів {len(series)}')
        for ts, open_n, total in series[-15:]:
            print(f'  {ts}  {open_n}/{total}')
    else:
        snap = snapshot(args.region)
        rows = sorted(snap.items(), key=lambda kv: kv[1]['open'] / max(kv[1]['total'], 1))
        print(f'{args.region.upper()}: реалмів {len(rows)}')
        for realm, cell in rows[:args.worst]:
            profs = ' '.join(f'{k}:{v}' for k, v in sorted(cell['by_prof'].items()))
            print(f'  {realm:<20} {cell["open"]:>2}/{cell["total"]:<3} {profs}')
