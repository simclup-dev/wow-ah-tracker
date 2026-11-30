"""Собівартість у часі — Етап 3 (датовані знімки) + Етап 8.3 (фіксація при закупівлі).

Доменне правило (`docs/08` §3): собівартість фіксується **в момент закупівлі
реагентів** і не плаває за ринком. Тому:

- `recipes.json` тримає ПОТОЧНУ собівартість — те, з чим працює UI й алерти;
- `cost_snapshots` тримає ІСТОРІЮ: що саме було чинним у кожен момент. Знімок
  ніколи не перезаписується, лише додається;
- `reagent_purchases` тримає факт: скільки й почому реально взяли.

Прибуток за минулий період рахується `basis_at(момент)`, а не сьогоднішніми
цінами — інакше повторюється помилка, через яку прибуток до 06.08.2026
відновити неможливо.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'ah_data.db'
RECIPES_PATH = BASE_DIR / 'recipes.json'
TOOLS_REAGENTS_PATH = BASE_DIR / 'tools_reagents.json'
SNAPSHOT_DIR = BASE_DIR / 'cost_snapshots'


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def init_cost_tables(db_path=None):
    conn = sqlite3.connect(db_path or DB_PATH)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS cost_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        taken_utc TEXT NOT NULL,
        source TEXT NOT NULL,
        reagents_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )''')
    c.execute('CREATE INDEX IF NOT EXISTS idx_cost_snapshots_taken ON cost_snapshots(taken_utc)')
    c.execute('''CREATE TABLE IF NOT EXISTS reagent_purchases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        recorded_utc TEXT NOT NULL,
        reagent_key TEXT NOT NULL,
        rank TEXT,
        item_id INTEGER,
        region TEXT,
        quantity INTEGER,
        unit_price INTEGER,
        source TEXT,
        note TEXT
    )''')
    c.execute('CREATE INDEX IF NOT EXISTS idx_purchases_recorded ON reagent_purchases(recorded_utc)')
    conn.commit()
    conn.close()


def _load(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except Exception:
        return default


def reagents_hash(reagents: dict) -> str:
    """Хеш саме секції reagents: правки формул предметів знімок не породжують."""
    canonical = json.dumps(reagents, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def latest_snapshot(db_path=None):
    conn = sqlite3.connect(db_path or DB_PATH)
    row = conn.execute(
        'SELECT taken_utc, source, reagents_hash, payload_json '
        'FROM cost_snapshots ORDER BY taken_utc DESC, id DESC LIMIT 1'
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {'taken_utc': row[0], 'source': row[1], 'hash': row[2],
            'reagents': json.loads(row[3])}


def snapshot_if_changed(source: str, recipes=None, db_path=None, when=None) -> bool:
    """Пише знімок, лише якщо секція reagents змінилась. -> чи писали.

    Викликати можна скільки завгодно часто: без змін — без запису.
    """
    recipes = recipes if recipes is not None else _load(RECIPES_PATH, {})
    reagents = recipes.get('reagents', {})
    if not reagents:
        return False

    digest = reagents_hash(reagents)
    last = latest_snapshot(db_path)
    if last and last['hash'] == digest:
        return False

    taken = when or utc_now_str()
    payload = json.dumps(reagents, sort_keys=True, ensure_ascii=False)

    conn = sqlite3.connect(db_path or DB_PATH)
    conn.execute(
        'INSERT INTO cost_snapshots (taken_utc, source, reagents_hash, payload_json) '
        'VALUES (?, ?, ?, ?)',
        (taken, source, digest, payload)
    )
    conn.commit()
    conn.close()

    # Копія на диск: БД може бути втрачена або згорнута, а історія собівартості
    # відновленню не підлягає взагалі.
    try:
        SNAPSHOT_DIR.mkdir(exist_ok=True)
        name = taken.replace(':', '').replace(' ', '-').replace('-', '', 2)
        (SNAPSHOT_DIR / f'{name}-{digest[:8]}.json').write_text(payload, encoding='utf-8')
    except OSError:
        pass  # файл — дублікат, БД лишається джерелом правди

    return True


def basis_at(when: str, db_path=None):
    """Собівартість, чинна на момент `when` ('YYYY-MM-DD HH:MM:SS').

    None, якщо на той момент знімків ще не було — це чесна відповідь
    «не знаємо», а не сьогоднішні ціни заднім числом.
    """
    conn = sqlite3.connect(db_path or DB_PATH)
    row = conn.execute(
        'SELECT payload_json FROM cost_snapshots WHERE taken_utc <= ? '
        'ORDER BY taken_utc DESC, id DESC LIMIT 1',
        (when,)
    ).fetchone()
    conn.close()
    return json.loads(row[0]) if row else None


def reagent_catalog():
    """{(key, rank): {'id', 'name', 'has_quality'}} зі списку реагентів профтулів.

    Якість є не в усіх: alloy, azeroot, crystal, gemdust, lens, mun_ink, sie_ink
    мають по два item-ID (rank1/rank2), а claw, fin, hide, lotus, leather, scale
    і моти — один, вони «просто є» (перевірено 2026-08-06). Для таких показувати
    «r2» — брехня в інтерфейсі, тому позначаємо їх окремо.
    """
    entries = _load(TOOLS_REAGENTS_PATH, []) or []
    ranks_per_key = {}
    for entry in entries:
        if entry.get('key') and entry.get('id'):
            ranks_per_key.setdefault(entry['key'], set()).add(entry.get('rank') or 'rank2')

    catalog = {}
    for entry in entries:
        key, rank = entry.get('key'), entry.get('rank')
        if key and entry.get('id'):
            catalog[(key, rank or 'rank2')] = {
                'id': entry['id'], 'name': entry.get('name'),
                'has_quality': len(ranks_per_key.get(key, ())) > 1,
            }
    return catalog


# Правило закупівлі (власник, 07.08.2026): дорожче за +20% від низу ринку не
# купується нічого й ніколи. Переплата в рази — це чистий збиток, а не гірша
# угода, тому такі рівні у VWAP не входять взагалі: інакше зникнення ринку
# видає «ціну», за якою закупівля не станеться.
#
# Тимчасовий дефіцит — очікуваний стан, а не поломка. Ринок можуть викупити,
# ціна тримається вищою тиждень і сповзає назад; це буває на одному-двох
# реагентах і рідко. Кап рахується від НИНІШНЬОГО низу ринку, тому такий зсув
# він переживає сам: піднявся весь ринок — піднялась і планка.
CAP_MULTIPLE = 1.2

# Низ ринку — середня ціна 10 найдешевших ОДИНИЦЬ, а не найдешевший рівень.
# При капі +20% один дрібний лот під ціною зсунув би планку і зрізав живий
# ринок; при 3× це було байдуже. Замір на 480 зрізах: якір по 10 одиницях дає
# недобір цілі у 10 зрізах, якір по найдешевшому рівню — у 13, і другий
# промахується на позиціях, де ринок насправді був (fin, sie_ink, alloy).
# Тонкий викид знизу трапився 2 рази з 480 — рідко, але саме він і псує.
ANCHOR_UNITS = 10


def _market_floor(ordered_levels, units=ANCHOR_UNITS):
    """Низ ринку: середня ціна `units` найдешевших одиниць."""
    taken = cost = 0
    for unit_price, qty in ordered_levels:
        take = min(units - taken, qty)
        if take <= 0:
            break
        cost += unit_price * take
        taken += take
    return cost / taken if taken else ordered_levels[0][0]


def _vwap_from_levels(levels, quantity, cap_multiple=CAP_MULTIPLE):
    """Executable VWAP на потрібний обсяг з готової драбини (price, qty).

    Спільне ядро для `market_vwap` (найсвіжіший зріз) і `historical_floor`
    (кожен зріз за N днів) — друга копія цієї формули вже раз коштувала
    фантазійної ціни 8091з/шт (07.08.2026), тому рахунок живе тут один раз.

    Рішення береться за ціною на весь обсяг, а не за найдешевшою одиницею
    (`docs/08` §7): найдешевший лот може бути на 3 одиниці зі 650. Рівні
    дорожчі за `cap_multiple × найдешевший` не беруться — «стільки ринок не
    дає», а не вигадана середня ціна.
    """
    ordered = sorted(levels)
    floor_price = _market_floor(ordered)
    cap_price = floor_price * cap_multiple

    remaining, total_cost, bought, ceiling = quantity, 0, 0, None
    above_cap = 0
    for unit_price, qty in ordered:
        if unit_price > cap_price:
            above_cap += qty
            continue
        take = min(remaining, qty)
        if take <= 0:
            continue
        bought += take
        total_cost += unit_price * take
        remaining -= take
        ceiling = unit_price
        if remaining == 0:
            break

    return {
        'bought': bought,
        'missing': remaining,
        'vwap': total_cost / bought if bought else None,
        'ceiling': ceiling,
        'total_cost': total_cost,
        'floor_price': floor_price,
        'cap_price': cap_price,
        'above_cap': above_cap,
        # Обсяг не набрався саме тому, що решта ринку — дорожча за кап,
        # а не тому, що лотів немає взагалі. Для інтерфейсу це різні речі.
        'capped': remaining > 0 and above_cap > 0,
    }


def market_vwap(item_id: int, region: str, quantity: int, db_path=None,
                cap_multiple: float = CAP_MULTIPLE):
    """Executable VWAP на потрібний обсяг за найсвіжішою драбиною."""
    conn = sqlite3.connect(db_path or DB_PATH)
    row = conn.execute(
        'SELECT MAX(timestamp) FROM commodity_depth WHERE region=? AND item_id=?',
        (region, item_id)
    ).fetchone()
    if not row or not row[0]:
        conn.close()
        return None
    levels = conn.execute(
        'SELECT unit_price, quantity FROM commodity_depth '
        'WHERE region=? AND item_id=? AND timestamp=?',
        (region, item_id, row[0])
    ).fetchall()
    conn.close()
    if not levels:
        return None

    result = _vwap_from_levels(levels, quantity, cap_multiple)
    result['timestamp'] = row[0]
    return result


HISTORICAL_FLOOR_DAYS = 14


def historical_floor(item_id: int, region: str, quantity: int, days: int = HISTORICAL_FLOOR_DAYS,
                     db_path=None, cap_multiple: float = CAP_MULTIPLE):
    """Найдешевший executable VWAP на `quantity` за останні `days` днів.

    Той самий обчислювач, що й `market_vwap` (`_vwap_from_levels`), лише
    прогнаний по КОЖНОМУ історичному зрізу — не сирий мінімум одиниці
    (той ловить одноразові викиди глибини, див. `docs/08` §5), а мінімум із
    цін, за якими обсяг реально можна було купити повністю. Зрізи, де обсяг
    під капом не набрався, у порівняння не йдуть — це не досяжна ціна.

    None, якщо за вікно жодного разу обсяг не набрався — чесна відповідь
    «не знаємо», а не заниження вигаданим числом.
    """
    conn = sqlite3.connect(db_path or DB_PATH)
    rows = conn.execute(
        'SELECT timestamp, unit_price, quantity FROM commodity_depth '
        'WHERE region=? AND item_id=? AND timestamp>=datetime(\'now\', ?) '
        'ORDER BY timestamp',
        (region, item_id, f'-{days} days')
    ).fetchall()
    conn.close()
    if not rows:
        return None

    by_ts = {}
    for ts, price, qty in rows:
        by_ts.setdefault(ts, []).append((price, qty))

    best = None
    for ts, levels in by_ts.items():
        r = _vwap_from_levels(levels, quantity, cap_multiple)
        if r['missing'] > 0 or r['vwap'] is None:
            continue  # обсяг не набрався під капом — ціна недосяжна, не рахуємо
        if best is None or r['vwap'] < best['vwap']:
            best = r
            best['timestamp'] = ts
    return best


def record_purchase(reagent_key, rank, item_id, region, quantity, unit_price,
                    source='manual', note=None, apply_to_recipes=True, db_path=None,
                    recipes_path=None):
    """Фіксує факт закупівлі й (за замовчуванням) робить її новою собівартістю.

    Собівартість = те, що СПЛАЧЕНО, тому запис іде в `recipes.json` і одразу
    породжує датований знімок. Ціни в `recipes.json` — у золоті, у драбині — у
    мідяках, тож переводимо тут, а не в місці виклику.
    """
    conn = sqlite3.connect(db_path or DB_PATH)
    conn.execute(
        'INSERT INTO reagent_purchases (recorded_utc, reagent_key, rank, item_id, '
        'region, quantity, unit_price, source, note) VALUES (?,?,?,?,?,?,?,?,?)',
        (utc_now_str(), reagent_key, rank, item_id, region, quantity,
         int(unit_price), source, note)
    )
    conn.commit()
    conn.close()

    if not apply_to_recipes:
        return False

    path = Path(recipes_path or RECIPES_PATH)
    recipes = _load(path, {})
    reagents = recipes.setdefault('reagents', {})
    entry = reagents.setdefault(reagent_key, {})
    rank_key = rank or 'rank2'
    # Схема — {"eu": N, "us": N}: EU і US мають різну ринкову ціну (hide 07.08
    # ЄС ~3600з проти US ~2300з), тому запис в один регіон не сміє чіпати
    # інший. Скаляр з дозавантаженого файлу (стара схема) замінюємо на dict.
    current = entry.get(rank_key)
    if not isinstance(current, dict):
        current = {}
    current[region] = round(int(unit_price) / 10000)
    entry[rank_key] = current
    path.write_text(json.dumps(recipes, indent=2, ensure_ascii=False), encoding='utf-8')

    return snapshot_if_changed(f'purchase:{reagent_key}:{rank}', recipes=recipes,
                               db_path=db_path)


if __name__ == '__main__':
    import sys
    init_cost_tables()
    if '--show' in sys.argv:
        snap = latest_snapshot()
        print(json.dumps(snap, ensure_ascii=False, indent=2) if snap else 'знімків немає')
    else:
        written = snapshot_if_changed('cli')
        print('знімок записано' if written else 'без змін — знімок не потрібен')
