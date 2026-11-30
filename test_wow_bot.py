"""Тести логіки бота без мережі: Telegram підмінений, БД тимчасова."""

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

import cost_basis
import wow_bot

FAILS = []
SENT = []


def check(name, got, want):
    if got != want:
        FAILS.append(f"{name}: очікувалось {want!r}, отримано {got!r}")


def check_true(name, cond, hint=''):
    if not cond:
        FAILS.append(f"{name}: умова не виконалась {hint}")


tmp = Path(tempfile.mkdtemp())
db = tmp / 'bot.db'
recipes_path = tmp / 'recipes.json'
targets_path = tmp / 'targets.json'
tools_path = tmp / 'tools.json'

recipes_path.write_text(json.dumps({'items': [], 'reagents': {'alloy': {'rank2': 170}}}))
targets_path.write_text(json.dumps([{'item_id': 238205, 'target_qty': 650}]))
# alloy має дві якості, hide — жодної: обидві гілки мають бути покриті.
tools_path.write_text(json.dumps([
    {'key': 'alloy', 'rank': 'rank1', 'id': 238204, 'name': 'Sterling Alloy'},
    {'key': 'alloy', 'rank': 'rank2', 'id': 238205, 'name': 'Sterling Alloy'},
    {'key': 'hide', 'rank': 'rank2', 'id': 238529, 'name': 'Majestic Hide'}]))

cost_basis.DB_PATH = db
cost_basis.RECIPES_PATH = recipes_path
cost_basis.TOOLS_REAGENTS_PATH = tools_path
cost_basis.SNAPSHOT_DIR = tmp / 'snaps'
cost_basis.init_cost_tables(db)

wow_bot.CHAT_ID = '42'
wow_bot.STATE_PATH = tmp / 'bot_state.json'
wow_bot.TARGETS_PATH = targets_path
wow_bot.api = lambda method, **payload: SENT.append((method, payload)) or {}

conn = sqlite3.connect(db)
conn.execute('''CREATE TABLE commodity_depth (region TEXT, item_id INTEGER,
                unit_price INTEGER, quantity INTEGER, timestamp TEXT)''')
# 200 одиниць по 100 з, решта по 115 з: найдешевший лот бреше про ціну партії.
# Розкид навмисно в межах капа (+20% від низу) — це нормальний ринок, а не
# обрив; інакше фікстура описувала б закупівлю, якої ніколи не станеться.
conn.executemany('INSERT INTO commodity_depth VALUES (?,?,?,?,?)',
                 [('us', 238205, 1_000_000, 200, '2026-08-06 12:00:00'),
                  ('us', 238205, 1_150_000, 1000, '2026-08-06 12:00:00'),
                  ('us', 238204, 5000, 500, '2026-08-06 12:00:00'),
                  ('us', 238529, 90000, 500, '2026-08-06 12:00:00')])
conn.commit()
conn.close()

# 1. Меню цін рахує VWAP на цільовий обсяг, а не мінімум.
rows = wow_bot.price_lines('us')
check('рядків у меню', len(rows), 3)
rows = {(r['key'], r['rank']): r for r in rows}
check('alloy має якість', rows[('alloy','rank2')]['has_quality'], True)
check('hide не має якості', rows[('hide','rank2')]['has_quality'], False)
check('підпис alloy з рангом', wow_bot.label(rows[('alloy','rank2')]), 'alloy r2')
check('підпис hide без рангу', wow_bot.label(rows[('hide','rank2')]), 'hide')
rows = [rows[('alloy','rank2')]]
expected_vwap = (1_000_000 * 200 + 1_150_000 * 450) / 650
check('vwap на 650 шт', rows[0]['unit_price'], int(expected_vwap))
check('ціна в золоті для ока', rows[0]['market'], round(expected_vwap / 10000))
check_true("vwap вищий за найдешевший лот", rows[0]["unit_price"] > 1_000_000)

# 2. Меню компактне: перемикач регіону, «всі», «один реагент» — і жодної
#    стіни з 16 кнопок.
SENT.clear()
wow_bot.send_price_menu('us')
method, payload = SENT[0]
check('надіслано повідомлення', method, 'sendMessage')
buttons = payload['reply_markup']['inline_keyboard']
check('рядків кнопок у меню', len(buttons), 3)
check_true('hide у тексті без рангу', '\nhide 9з' in payload['text'].replace('<code>','').replace('</code>',''), payload['text'])
check('перемикач на EU', buttons[0][0]['callback_data'], 'region|eu')
check('кнопка «всі»', buttons[1][0]['callback_data'], 'fixall|')
check('кнопка вибору одного', buttons[2][0]['callback_data'], 'pick|')
check_true('ключ рецепта видно в тексті', 'alloy r2' in payload['text'], payload['text'][:200])

# 2б. Вибір одного реагента дає сітку кнопок.
SENT.clear()
wow_bot.send_picker()
grid = SENT[0][1]['reply_markup']['inline_keyboard']
check_true('кнопка фіксації конкретного реагента',
           any(b['callback_data'] == 'fix|alloy|rank2' for row in grid for b in row), str(grid))

# 3. Кнопка фіксує ринкову ціну й ЗВІТУЄ, що саме і де зафіксовано.
SENT.clear()
wow_bot.handle_callback({'id': '1', 'data': 'fix|alloy|rank2', 'from': {'id': 42}})
report = SENT[-1][1]['text']
for must in ('alloy r2', 'US', '170', 'Sterling Alloy', '650 шт'):
    check_true(f'у підтвердженні є «{must}»', must in report, report)
basis = json.loads(recipes_path.read_text())['reagents']['alloy']['rank2']['us']
check('собівартість = VWAP у золоті', basis, round(expected_vwap / 10000))
snaps = sqlite3.connect(db).execute('SELECT COUNT(*) FROM cost_snapshots').fetchone()[0]
check('з\'явився знімок', snaps, 1)

# 4. Ручна ціна має пріоритет над ринковою.
SENT.clear()
wow_bot.handle_text({'chat': {'id': 42}, 'text': 'alloy r2 190'})
check('ручна ціна записана', json.loads(recipes_path.read_text())['reagents']['alloy']['rank2']['us'], 190)
purchases = sqlite3.connect(db).execute(
    'SELECT source, unit_price FROM reagent_purchases ORDER BY id').fetchall()
check('обидві закупівлі у журналі', len(purchases), 2)
check('друга — ручна', purchases[1], ('manual', 1_900_000))

# 5. Застаріла пропозиція не мовчить, а каже про це.
SENT.clear()
wow_bot.STATE_PATH.write_text('{}')
wow_bot.handle_callback({'id': '2', 'data': 'fix|claw|rank2', 'from': {'id': 42}})
check_true('попередження про застарілі ціни',
           'застаріл' in SENT[-1][1]['text'], str(SENT[-1]))

# 6. Чужий чат не керує собівартістю — з ЖИВОЮ пропозицією, інакше тест
#    проходив би просто тому, що пропозиція застаріла (хибно-зелений).
SENT.clear()
wow_bot.send_price_menu('us')
before = json.loads(recipes_path.read_text())['reagents']['alloy']['rank2']['us']
wow_bot.handle_text({'chat': {'id': 999}, 'text': 'alloy r2 1'})
check('чужий текст не змінює собівартість',
      json.loads(recipes_path.read_text())['reagents']['alloy']['rank2']['us'], before)
wow_bot.handle_callback({'id': '3', 'data': 'fix|alloy|rank2', 'from': {'id': 999}})
check('чужа кнопка не змінює собівартість',
      json.loads(recipes_path.read_text())['reagents']['alloy']['rank2']['us'], before)

# 7. Контрольна перевірка: СВОЯ пропозиція в тому ж стані спрацьовує —
#    інакше пункт 6 нічого не доводить.
wow_bot.handle_text({'chat': {'id': 42}, 'text': 'alloy r2 111'})
check('своя ціна в тому ж стані застосовується',
      json.loads(recipes_path.read_text())['reagents']['alloy']['rank2']['us'], 111)

# 8. Таймер перевиставлення й день докрафту живуть у стані бота.
SENT.clear()
due = wow_bot.press_repost(wow_bot.datetime.fromisoformat('2026-08-06 14:00').replace(tzinfo=wow_bot.sched.TZ))
check('строк через 4 години', due.strftime('%H:%M'), '18:00')
check_true('строк збережено', json.loads(wow_bot.STATE_PATH.read_text())['repost_due'].startswith('2026-08-06T18:00'))

wow_bot.handle_callback({'id': '4', 'data': 'craft|started', 'from': {'id': 42}})
today = wow_bot.now_local().strftime('%Y-%m-%d')
check('«Почав» записано', json.loads(wow_bot.STATE_PATH.read_text())['craft_days'][today]['status'], 'started')
check_true('бот підтвердив', 'більше не турбую' in SENT[-1][1]['text'], str(SENT[-1]))

# 9. /floor: вікно 3 vs 14 днів реально різні, кнопка перемикає, вибір живе
#    у стані. Фікстура ставить дешевий зріз 10 днів тому — його бачить лише
#    14-денне вікно; інакше тест проходив би на однакових числах.
import datetime as _dt
_now = _dt.datetime.utcnow()
_ts = lambda hours: (_now - _dt.timedelta(hours=hours)).strftime('%Y-%m-%d %H:%M:%S')
conn = sqlite3.connect(db)
conn.executemany('INSERT INTO commodity_depth VALUES (?,?,?,?,?)',
                 [('us', 238204, 400_000, 500, _ts(24 * 10)),
                  ('us', 238204, 700_000, 500, _ts(24)),
                  ('us', 238204, 700_000, 500, _ts(1))])
conn.commit()
conn.close()

by_key = lambda rows: {(r['key'], r['rank']): r for r in rows}
f3 = by_key(wow_bot.floor_lines('us', 3))[('alloy', 'rank1')]
f14 = by_key(wow_bot.floor_lines('us', 14))[('alloy', 'rank1')]
check('дно за 3 дні', f3['floor'], 70)
check('дно за 14 днів', f14['floor'], 40)
check_true('вузьке вікно не бачить старого дна', f3['floor'] > f14['floor'],
           f"{f3['floor']} vs {f14['floor']}")

SENT.clear()
wow_bot.handle_text({'chat': {'id': 42}, 'text': '/floor 3'})
payload = SENT[-1][1]
keyboard = payload['reply_markup']['inline_keyboard']
check_true('у заголовку вікно 3 дні', 'дно за 3 дні' in payload['text'], payload['text'][:120])
check('кнопки вікон', [b['callback_data'] for b in keyboard[0]],
      ['floordays|3', 'floordays|14'])
check_true('активне вікно помічене галочкою', keyboard[0][0]['text'].startswith('✅'),
           str(keyboard[0]))
check('вибір збережено', json.loads(wow_bot.STATE_PATH.read_text())['floor_days'], 3)

SENT.clear()
wow_bot.handle_text({'chat': {'id': 42}, 'text': '/floor'})
check_true('/floor без аргументу пам\'ятає вибір',
           'дно за 3 дні' in SENT[-1][1]['text'], SENT[-1][1]['text'][:120])

SENT.clear()
wow_bot.handle_callback({'id': '5', 'data': 'floordays|14', 'from': {'id': 42}})
payload = SENT[-1][1]
check_true('кнопка перемкнула на 14 днів', 'дно за 14 днів' in payload['text'],
           payload['text'][:120])
check_true('галочка переїхала на 14д',
           payload['reply_markup']['inline_keyboard'][0][1]['text'].startswith('✅'),
           str(payload['reply_markup']['inline_keyboard'][0]))

SENT.clear()
wow_bot.handle_text({'chat': {'id': 42}, 'text': '/floor 7'})
check_true('невідоме вікно не мовчить, а підказує',
           'Вікно дна' in SENT[-1][1]['text'], str(SENT[-1]))
check_true('відмова не перезаписала вибір',
           json.loads(wow_bot.STATE_PATH.read_text())['floor_days'] == 14,
           wow_bot.STATE_PATH.read_text())

if FAILS:
    print('FAIL')
    for f in FAILS:
        print(' -', f)
    sys.exit(1)
print('OK: тести бота пройдені')
