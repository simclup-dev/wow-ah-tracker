"""Негативний тест драбини цін (вимога docs/09, Етап 1).

Запуск: .venv/bin/python scripts/test_price_ladder.py
"""

import json
import sys

from price_ladder import ladder, split_variants, variant_of, variants_json

FAILS = []


def check(name, got, want):
    if got != want:
        FAILS.append(f"{name}: очікувалось {want!r}, отримано {got!r}")


def lot(buyout, quantity=1, bonus=None):
    return {'buyout': buyout, 'quantity': quantity, 'bonus_lists': bonus or []}


# 1. Відомий набір: 6 лотів по 1 юніту.
lots = [lot(100), lot(140), lot(120), lot(500), lot(300), lot(160)]
L = ladder(lots)
check('d1', L['d1'], 100)
check('d2', L['d2'], 120)
check('d3', L['d3'], 140)
check('d5', L['d5'], 300)
check('d10 при 6 юнітах', L['d10'], None)   # головний негативний випадок
check('units', L['units'], 6)
check('lots', L['lots'], 6)
check('min_price', L['min_price'], 100)
check('median парне n', L['median'], (140 + 160) // 2)
check('cost10 = сума всіх 6', L['cost10'], 100 + 120 + 140 + 160 + 300 + 500)

# 2. Лотів менше за глибину — узагалі один лот.
L1 = ladder([lot(777)])
check('один лот d1', L1['d1'], 777)
check('один лот d2', L1['d2'], None)
check('один лот median', L1['median'], 777)
check('один лот cost10', L1['cost10'], 777)

# 3. Порожній набір.
L0 = ladder([])
check('порожньо d1', L0['d1'], None)
check('порожньо units', L0['units'], 0)
check('порожньо median', L0['median'], None)
check('порожньо min', L0['min_price'], None)
check('порожньо cost10', L0['cost10'], None)

# 4. Стек: quantity>1 дає кілька юнітів за ціною buyout/quantity.
Ls = ladder([lot(300, quantity=3), lot(50)])
check('стек units', Ls['units'], 4)
check('стек lots', Ls['lots'], 2)
check('стек d1', Ls['d1'], 50)
check('стек d2', Ls['d2'], 100)   # 300/3
check('стек d4 відсутній у DEPTHS, d5', Ls['d5'], None)
check('стек median', Ls['median'], (100 + 100) // 2)

# 5. Непарна медіана.
check('median непарне n', ladder([lot(10), lot(20), lot(90)])['median'], 20)

# 6. Сміття відкидається: buyout=0 і quantity=0.
Lg = ladder([lot(0), lot(500, quantity=0), lot(70)])
check('сміття units', Lg['units'], 1)
check('сміття lots', Lg['lots'], 1)
check('сміття d1', Lg['d1'], 70)

# 7. Стат-варіанти розділяються, шумові bonus-ID не заважають.
# Комбінації взяті з заміру 6 реалмів US 2026-08-06 (Clampers/Snippers/Quill).
vlots = [
    lot(100, bonus=[8952, 12251, 12253, 12502]),
    lot(130, bonus=[8952, 12251, 12253, 12502]),
    lot(90, bonus=[8953, 12251, 12253, 12502]),
    lot(80, bonus=[12251, 12253, 12502]),      # базовий варіант — окреме відро
]
V = split_variants(vlots)
check('варіанти ключі', sorted(V), ['8952', '8953', 'base'])
check('8952 d1', V['8952']['d1'], 100)
check('8952 units', V['8952']['units'], 2)
check('8953 d1', V['8953']['d1'], 90)
check('8953 d2', V['8953']['d2'], None)
check('base d1', V['base']['d1'], 80)
check('змішана драбина d1', ladder(vlots)['d1'], 80)  # без розрізнення — інший ринок
check('variant_of чистий шум -> base', variant_of(lot(1, bonus=[12251, 12253, 12499])), 'base')

# 8. Пара ID НЕ однакова на всіх предметах: Skinning Knife/Pickaxe/Sickle — 8955/8956.
# Список дозволених ID злив би їх у базовий варіант мовчки.
K = split_variants([
    lot(500, bonus=[8955, 12251, 12253, 12502]),
    lot(400, bonus=[8956, 12251, 12253, 12502]),
    lot(300, bonus=[8862, 12251, 12253, 12502]),
])
check('8955/8956/8862 як окремі ключі', sorted(K), ['8862', '8955', '8956'])
check('невідомий майбутній ID не зникає', sorted(split_variants([lot(1, bonus=[99999, 12251])])), ['99999'])
check('кілька стат-ID -> стабільний складений ключ',
      variant_of(lot(1, bonus=[8953, 8862, 12502])), '8862,8953')

# 9. variants_json: None, коли всі лоти базові (розріз дублював би сам рядок).
check('variants_json тільки base', variants_json([lot(80, bonus=[12251, 12253, 12502])]), None)
check('variants_json порожньо', variants_json([]), None)
parsed = json.loads(variants_json(vlots))
check('variants_json round-trip', parsed['8953']['d1'], 90)
check('variants_json містить base', parsed['base']['units'], 1)

if FAILS:
    print('FAIL')
    for f in FAILS:
        print(' -', f)
    sys.exit(1)
print('OK: усі перевірки драбини пройдені')
