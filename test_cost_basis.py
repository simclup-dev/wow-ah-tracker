"""Негативні тести собівартості в часі (Етап 3 + 8.3).

Запуск: venv/bin/python test_cost_basis.py — мережа не потрібна.
"""

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

import cost_basis as cb

FAILS = []


def check(name, got, want):
    if got != want:
        FAILS.append(f"{name}: очікувалось {want!r}, отримано {got!r}")


def check_true(name, cond, hint=''):
    if not cond:
        FAILS.append(f"{name}: умова не виконалась {hint}")


tmpdir = Path(tempfile.mkdtemp())
db = tmpdir / 'test.db'
recipes_path = tmpdir / 'recipes.json'
cb.SNAPSHOT_DIR = tmpdir / 'snapshots'
cb.init_cost_tables(db)

R1 = {'items': [], 'reagents': {'alloy': {'rank1': 100, 'rank2': 170},
                                'claw': {'rank1': 0, 'rank2': 130}}}
recipes_path.write_text(json.dumps(R1), encoding='utf-8')

# 1. Перший знімок пишеться, повторний виклик без змін — ні.
check('перший знімок', cb.snapshot_if_changed('test', recipes=R1, db_path=db,
                                              when='2026-08-01 10:00:00'), True)
check('повтор без змін', cb.snapshot_if_changed('test', recipes=R1, db_path=db), False)

# 2. Зміна ЛИШЕ у формулах предметів знімка не породжує — стежимо за reagents.
R_items = json.loads(json.dumps(R1))
R_items['items'] = [{'id': 1, 'formula': 'claw + 200'}]
check('правка формул не є зміною собівартості',
      cb.snapshot_if_changed('test', recipes=R_items, db_path=db), False)

# 3. Зміна ціни реагента — новий знімок, старий НЕ перезаписано.
R2 = json.loads(json.dumps(R1))
R2['reagents']['alloy']['rank2'] = 240
check('зміна ціни -> новий знімок',
      cb.snapshot_if_changed('test', recipes=R2, db_path=db, when='2026-08-05 10:00:00'), True)
count = sqlite3.connect(db).execute('SELECT COUNT(*) FROM cost_snapshots').fetchone()[0]
check('знімки накопичуються, не затираються', count, 2)

# 4. Головне: собівартість НА МОМЕНТ, а не сьогоднішня.
check('до зміни діє стара ціна', cb.basis_at('2026-08-03 00:00:00', db)['alloy']['rank2'], 170)
check('після зміни діє нова', cb.basis_at('2026-08-06 00:00:00', db)['alloy']['rank2'], 240)
check('рівно в момент знімка діє новий', cb.basis_at('2026-08-05 10:00:00', db)['alloy']['rank2'], 240)

# 5. До першого знімка чесна відповідь «не знаємо», а не підстановка нинішніх цін.
check('до історії — None', cb.basis_at('2020-01-01 00:00:00', db), None)

# 6. VWAP береться на ВЕСЬ обсяг, а не за найдешевшим лотом.
conn = sqlite3.connect(db)
conn.execute('''CREATE TABLE commodity_depth (region TEXT, item_id INTEGER,
                unit_price INTEGER, quantity INTEGER, timestamp TEXT)''')
levels = [(100, 3), (105, 10), (110, 100)]      # найдешевше — лише 3 одиниці
conn.executemany('INSERT INTO commodity_depth VALUES (?,?,?,?,?)',
                 [('us', 555, p, q, '2026-08-06 12:00:00') for p, q in levels])
# старіший зріз мусить ігноруватись
conn.execute("INSERT INTO commodity_depth VALUES ('us',555,1,9999,'2026-08-01 12:00:00')")
conn.commit()
conn.close()

v = cb.market_vwap(555, 'us', 13, db)
check('vwap на 13 одиниць', v['vwap'], (100 * 3 + 105 * 10) / 13)
check('стеля партії', v['ceiling'], 105)
check('узято повністю', v['missing'], 0)
check('береться найсвіжіший зріз', v['timestamp'], '2026-08-06 12:00:00')

v_big = cb.market_vwap(555, 'us', 1000, db)
check('обсягу не вистачило — видно скільки', v_big['missing'], 1000 - 113)
check('мілкий ринок — це не обрив', v_big['capped'], False)
check('немає предмета -> None', cb.market_vwap(999, 'us', 10, db), None)

# 6a. Обрив ринку: реальний випадок 07.08.2026, US lens rank2. Дешевий бік дає
# 183 одиниці по ~276, далі порожньо аж до 19000 — до фікса VWAP на цілі 250
# видавав 8091 з/шт, ціну, за якою власник не купить ніколи.
conn = sqlite3.connect(db)
lens = [(2_759_800, 56), (2_759_900, 63), (2_809_900, 23), (2_906_000, 10),
        (3_004_800, 2), (3_006_000, 24), (3_006_200, 4), (4_006_000, 1),
        (190_000_000, 4), (199_000_000, 4), (340_000_000, 16), (444_444_400, 4)]
conn.executemany('INSERT INTO commodity_depth VALUES (?,?,?,?,?)',
                 [('us', 240973, p, q, '2026-08-07 08:58:07') for p, q in lens])
conn.commit()
conn.close()

lv = cb.market_vwap(240973, 'us', 250, db)
check('фантазійні рівні у VWAP не входять', round(lv['vwap'] / 10000), 281)
check('узято рівно те, що є під капом', lv['bought'], 182)
check('видно, скільки не набралось', lv['missing'], 250 - 182)
check('позначено саме як обрив ринку', lv['capped'], True)
check('обсяг вище капа порахований', lv['above_cap'], 29)
check('стеля партії — реальна, не фантазійна', lv['ceiling'], 3_006_200)
check('низ ринку — не поодинокий лот', round(lv['floor_price'] / 10000), 276)
check('планка = низ +20%', round(lv['cap_price'] / 10000), 331)
# Контрольна: без обриву кап нічого не змінює — гейт має розрізняти два стани.
lv_small = cb.market_vwap(240973, 'us', 100, db)
check('коли обсяг набрався, обриву немає', lv_small['capped'], False)
check('і ціна та сама, що й без капа', round(lv_small['vwap'] / 10000), 276)

# 6b. Дзеркальна пастка: один дрібний лот під ринком не сміє зсунути планку.
# Саме через це якір — середня 10 найдешевших одиниць, а не найдешевший рівень:
# при капі +20% якір по d1 зрізав би тут увесь справжній ринок.
conn = sqlite3.connect(db)
outlier = [(50_000, 1)] + [(1_000_000, 300)]     # 1 шт по 5з, решта ринку по 100з
conn.executemany('INSERT INTO commodity_depth VALUES (?,?,?,?,?)',
                 [('us', 777, p, q, '2026-08-07 09:00:00') for p, q in outlier])
conn.commit()
conn.close()

ov = cb.market_vwap(777, 'us', 200, db)
check('дрібний викид знизу не зсуває низ ринку', round(ov['floor_price']), 905_000)
check('справжній ринок лишився доступним', ov['bought'], 200)
check('обриву немає', ov['capped'], False)

# 7. Закупівля: фіксується факт, оновлюється собівартість, з'являється знімок.
before = sqlite3.connect(db).execute('SELECT COUNT(*) FROM cost_snapshots').fetchone()[0]
cb.record_purchase('alloy', 'rank2', 238205, 'us', quantity=650,
                   unit_price=1_900_000, source='test', db_path=db,
                   recipes_path=recipes_path)
after_recipes = json.loads(recipes_path.read_text())
check('собівартість оновлена в золоті', after_recipes['reagents']['alloy']['rank2']['us'], 190)
after = sqlite3.connect(db).execute('SELECT COUNT(*) FROM cost_snapshots').fetchone()[0]
check('закупівля породила знімок', after, before + 1)
purchase = sqlite3.connect(db).execute(
    'SELECT reagent_key, rank, quantity, unit_price, source FROM reagent_purchases'
).fetchall()
check('факт закупівлі записано', purchase, [('alloy', 'rank2', 650, 1_900_000, 'test')])

# 8. Відмова застосовувати: факт лишається, собівартість не чіпається.
cb.record_purchase('claw', 'rank2', 238528, 'us', quantity=10, unit_price=5_000_000,
                   source='test-noapply', apply_to_recipes=False, db_path=db,
                   recipes_path=recipes_path)
check('без apply собівартість не змінилась',
      json.loads(recipes_path.read_text())['reagents']['claw']['rank2'], 130)
check('але факт закупівлі збережено',
      sqlite3.connect(db).execute('SELECT COUNT(*) FROM reagent_purchases').fetchone()[0], 2)

# 9. Файлова копія знімків існує.
check_true('знімки продубльовані на диск',
           cb.SNAPSHOT_DIR.exists() and any(cb.SNAPSHOT_DIR.iterdir()),
           str(cb.SNAPSHOT_DIR))

if FAILS:
    print('FAIL')
    for f in FAILS:
        print(' -', f)
    sys.exit(1)
print('OK: усі тести собівартості пройдені')
