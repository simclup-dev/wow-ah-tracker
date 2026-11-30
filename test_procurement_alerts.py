"""Негативні тести детектора вигоди (Етап 5, крок 1). Без мережі.

Головне, що тут перевіряється: аномальна драбина не потрапляє в ряд, з якого
рахується база порівняння. Один поганий лист — дрібниця; отруєний медіан
робить звичайну ціну «сильною» назавжди й мовчки.
"""

import sys

import cost_basis
import procurement_alerts as pa

FAILS = []


def check(name, got, want):
    if got != want:
        FAILS.append(f"{name}: очікувалось {want!r}, отримано {got!r}")


# Реальна драбина us lens rank2 за 07.08: 183 одиниці дешевого боку, далі
# обрив до 19000 і вище. Ціль — 250.
LENS = [(2_759_800, 56), (2_759_900, 63), (2_809_900, 23), (2_906_000, 10),
        (3_004_800, 2), (3_006_000, 24), (3_006_200, 4), (4_006_000, 1),
        (190_000_000, 4), (199_000_000, 10), (199_000_000 + 1, 4),
        (340_000_000, 16), (444_444_400, 4)]

# Здорова драбина: розкид у межах стелі, обсяг набирається.
HEALTHY = [(1_000_000, 200), (1_150_000, 1000)]

# 1. Аномалія не дає ціни на цільовий обсяг — і це видно як missing.
anomaly = pa.calculate_vwap(LENS, 250)
check('фантазійні рівні не входять у ціну', round(anomaly['vwap'] / 10000), 281)
check('обсяг не набрався під стелею', anomaly['missing'], 250 - 182)
check('стеля = низ ринку +20%', round(anomaly['cap_price'] / 10000), 331)

# 2. І тому зріз не потрапляє в ряд порівняння: build_group_series відкидає
#    рядки з missing > 0. Це і є захист бази від отруєння.
check('аномальний зріз відкидається з ряду', anomaly['missing'] > 0, True)

# 3. Контрольна: здорова драбина рахується як раніше, стеля не заважає.
healthy = pa.calculate_vwap(HEALTHY, 650)
check('здоровий ринок — повний обсяг', healthy['missing'], 0)
check('здорова ціна не змінилась',
      healthy['vwap'], (1_000_000 * 200 + 1_150_000 * 450) / 650)
check('здоровий зріз лишається в ряді', healthy['missing'] == 0, True)

# 4. Порожня драбина не падає й не вигадує ціну.
empty = pa.calculate_vwap([], 100)
check('порожня драбина -> None', empty['vwap'], None)
check('і весь обсяг лишається недобраним', empty['missing'], 100)

# 5. Головне: розрахунок ОДИН на проєкт. Якщо тут з'явиться друга формула,
#    вона розійдеться з cost_basis тихо — як розійшлась 07.08.
same = cost_basis._market_floor(sorted(LENS)) * cost_basis.CAP_MULTIPLE
check('стеля береться з cost_basis, не своя', anomaly['cap_price'], same)

# 6. Гард готовності мусить рости разом з вікном. Вікно 14 днів із порогом
#    у 9 годин — гірше за старе: та сама шумова медіана, але під виглядом
#    двотижневої бази. Тому поріг перевіряємо явно.
settings = pa.load_json(pa.SETTINGS_PATH, {})
if settings:
    window_days = settings['lookback_hours'] / 24
    guard_days = settings['minimum_span_hours'] / 24
    check('вікно порівняння — 14 днів', round(window_days), 14)
    check_span = guard_days >= window_days / 2
    check('гард покриває хоча б половину вікна', check_span, True)
    # При ~35 зрізах на добу половина вікна це ~245 точок: вʼязати має span,
    # а points лишається запобіжником проти рідких даних, не навпаки.
    check('points не вʼязне раніше за span',
          settings['minimum_points'] <= guard_days * 35, True)

# 7. База «біля дна» — процентиль, а не мінімум. Ряд навмисно з одним
#    провалом: саме така форма (99 звичайних зрізів + один викид) ламала
#    старе правило, бо мінімум ставав недосяжним.
NORMAL = [1000.0] * 99 + [500.0]
cfg = {'near_low_baseline_percentile': 10, 'near_low_percent': 3.0}
check('мінімум ряду — сам викид', min(NORMAL), 500.0)
check('довідковий рівень не є викидом', pa.floor_reference(NORMAL, cfg), 1000.0)

def in_zone(price, values, settings):
    return price <= pa.floor_reference(values, settings) * (
        1 + settings['near_low_percent'] / 100)

check('звичайна дешева ціна тепер у зоні', in_zone(1000.0, NORMAL, cfg), True)
check('дорога ціна в зону не потрапляє', in_zone(1400.0, NORMAL, cfg), False)
# Контроль: за старим правилом (від мінімуму) та сама ціна лишалась би поза
# зоною — інакше тест нічого не доводить про зміну.
check('за старим правилом вона була поза зоною',
      1000.0 <= min(NORMAL) * 1.03, False)

# 7б. Без налаштування або на короткому ряді — чесний відкат на мінімум,
#     а не вигаданий рівень з трьох точок.
check('немає налаштування -> мінімум', pa.floor_reference(NORMAL, {}), 500.0)
check('короткий ряд -> мінімум', pa.floor_reference([5.0, 9.0, 7.0], cfg), 5.0)

# 7в. Живі налаштування мусять відповідати рішенню 03.09: інакше файл
#     розійдеться з кодом мовчки.
if settings:
    check('база — 10-й процентиль', settings.get('near_low_baseline_percentile'), 10)
    check('допуск 3%', settings['near_low_percent'], 3.0)

# 8. --scheduled мусить шукати нагоди, а не лише п'ятничний звіт. Це та сама
#    пастка, через яку перевірка де-факто йшла раз на 3 години.
import argparse, io, contextlib
calls = []
orig_opportunity, orig_friday = pa.run_opportunity_check, pa.run_friday_report
pa.run_opportunity_check = lambda: calls.append('opportunity')
pa.run_friday_report = lambda force=False: calls.append('friday')
orig_argv = sys.argv
sys.argv = ['procurement_alerts.py', '--scheduled']
try:
    pa.main()
finally:
    sys.argv = orig_argv
    pa.run_opportunity_check, pa.run_friday_report = orig_opportunity, orig_friday
check('--scheduled робить обидві роботи', calls, ['opportunity', 'friday'])

if FAILS:
    print('FAIL')
    for f in FAILS:
        print(' -', f)
    sys.exit(1)
print('OK: тести детектора вигоди пройдені')
