"""Тести політики сповіщень: нічна тиша й вимкнені канали.

Головне, що перевіряється: тиша гасить виклик ДО зміни стану. Якби гасився
лише лист, нічний перехід згорів би, і вранці сигналу не було б — тобто
«тиша» тихо перетворилась би на «втрачено».
"""

import json
import sys
from datetime import datetime

import alert_policy
import bot_schedule as sched

FAILS = []


def check(name, got, want):
    if got != want:
        FAILS.append(f"{name}: очікувалось {want!r}, отримано {got!r}")


def check_true(name, cond, hint=''):
    if not cond:
        FAILS.append(f"{name}: умова не виконалась {hint}")


at = lambda h, m=0: datetime(2026, 9, 4, h, m, tzinfo=sched.TZ)

# Розділи 1–3 перевіряють логіку тиші на дефолтах коду, а не на живому файлі:
# з 24.10 ринкові канали у файлі вимкнені, і тиша на них не перевірялась би.
LIVE_POLICY = alert_policy.POLICY_PATH
alert_policy.POLICY_PATH = LIVE_POLICY.with_name('alert_policy.absent-for-test.json')

# 1. Вікно тиші — рівно те, про яке домовлялись: пишемо з 09:00 до 01:00.
check('о 02:00 мовчимо', bool(alert_policy.blocked('procurement', at(2))), True)
check('о 08:59 мовчимо', bool(alert_policy.blocked('procurement', at(8, 59))), True)
check('о 09:00 пишемо', alert_policy.blocked('procurement', at(9)), None)
check('о 00:59 пишемо', alert_policy.blocked('procurement', at(0, 59)), None)
check('о 01:00 мовчимо', bool(alert_policy.blocked('procurement', at(1))), True)
check('опівдні пишемо', alert_policy.blocked('restock', at(12)), None)

# 2. Вікно НЕ дублюється: якщо його зсунути в bot_schedule, політика їде разом.
#    Інакше друга копія правила пережила б виправлення першої.
saved = sched.QUIET_END
try:
    sched.QUIET_END = sched.time(11, 0)
    check('вікно береться з bot_schedule, а не своє',
          bool(alert_policy.blocked('procurement', at(10))), True)
finally:
    sched.QUIET_END = saved
check('після відкату о 10:00 знову можна',
      alert_policy.blocked('procurement', at(10)), None)

# 3. Реалмові сповіщення вимкнені — і вдень теж, це не про тишу.
check_true('реалми мовчать удень',
           'вимкнено' in (alert_policy.blocked('realm_passing', at(12)) or ''),
           str(alert_policy.blocked('realm_passing', at(12))))

# 4. Інфраструктура тиші не підкоряється: тихо загублене «колектор помер»
#    означає ранок без даних.
check('падіння проходить і вночі', alert_policy.blocked('infra', at(3)), None)

# 5. Невідомий канал блокується, а не протікає мовчки.
check_true('нове місце відправки не протікає',
           'невідомий канал' in (alert_policy.blocked('bananas', at(12)) or ''),
           str(alert_policy.blocked('bananas', at(12))))

alert_policy.POLICY_PATH = LIVE_POLICY

# 6. Живий конфіг мусить відповідати домовленості 04.09 — інакше файл
#    розійдеться з кодом мовчки.
if alert_policy.POLICY_PATH.exists():
    live = alert_policy.policy()
    check('реалми вимкнені у файлі', live['realm_passing']['enabled'], False)
    check('ціни підкоряються тиші', live['procurement']['quiet_hours'], True)
    check('глибина підкоряється тиші', live['restock']['quiet_hours'], True)
    check('інфраструктура поза тишею', live['infra']['quiet_hours'], False)
    # власник 24.10: ринкові сповіщення вимкнені, інфраструктура пише далі.
    check('ціни вимкнені у файлі', live['procurement']['enabled'], False)
    check('глибина вимкнена у файлі', live['restock']['enabled'], False)
    check('докрафт вимкнений у файлі', live['craft']['enabled'], False)
    check('інфраструктура увімкнена', live['infra']['enabled'], True)

# 7. Гейт стоїть ДО стану: нічний прогін не чіпає файл стану алертів.
import procurement_alerts as pa
touched = []
pa.save_json_atomic = lambda path, data: touched.append(path)
real_now = alert_policy.now_local
alert_policy.now_local = lambda: at(3)
try:
    pa.run_opportunity_check()
finally:
    alert_policy.now_local = real_now
check('нічний прогін не змінив стан алертів', touched, [])

if FAILS:
    print('FAIL')
    for f in FAILS:
        print(' -', f)
    sys.exit(1)
print('OK: тести політики сповіщень пройдені')
