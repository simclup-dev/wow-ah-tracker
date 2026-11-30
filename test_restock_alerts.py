"""Негативні тести сигналу «глибина повернулась» (Етап 8.4). Без мережі."""

import sys
from datetime import datetime, timedelta, timezone

import bot_schedule as sched
import restock_alerts as ra

FAILS = []


def check(name, got, want):
    if got != want:
        FAILS.append(f"{name}: очікувалось {want!r}, отримано {got!r}")


def at(hour, minute=0, day=7):
    """Момент за київським часом, приведений до UTC."""
    return datetime(2026, 8, day, hour, minute, tzinfo=sched.TZ).astimezone(timezone.utc)


DEFICIT = {'available': False}
OK = {'available': True}

# 1. Постійна доступність мовчить: подія — це перехід, а не стан.
fire, state = ra.decide(at(12), OK, None)
check('доступно від початку — тиші не порушуємо', fire, False)
fire, state = ra.decide(at(13), OK, state)
check('і далі мовчить', fire, False)

# 2. Дефіцит запам'ятовується, а повернення глибини — пише.
fire, state = ra.decide(at(12), DEFICIT, None)
check('на дефіциті не пишемо', fire, False)
check('дефіцит запам'"'"'ятався', state['deficit_seen'], True)
fire, state = ra.decide(at(13), OK, state)
check('повернення глибини -> сигнал', fire, True)

# 3. Другий раз поспіль не повторюється — прапорець витрачено.
fire, state = ra.decide(at(14), OK, state)
check('повтор без нового дефіциту мовчить', fire, False)

# 4. Тремтіння навколо цілі не перетворюється на чергу листів.
fire, state = ra.decide(at(14, 15), DEFICIT, state)
fire, state = ra.decide(at(14, 30), OK, state)
check('кулдаун глушить тремтіння', fire, False)
check('але подія не загублена — прапорець лишився', state['deficit_seen'], True)
fire, state = ra.decide(at(17), OK, state)
check('після кулдауна сигнал проходить', fire, True)

# 5. Ніч: не пишемо, але й не витрачаємо подію.
fire, night = ra.decide(at(2), DEFICIT, None)
fire, night = ra.decide(at(3), OK, night)
check('уночі мовчимо', fire, False)
check('подія збережена до ранку', night['deficit_seen'], True)
fire, night = ra.decide(at(9, 5), OK, night)
check('вранці сигнал приходить', fire, True)

# 6. Головне заперечення: якщо до ранку вікно закрилось — сигналу немає взагалі.
#    Лист про можливість, якої вже нема, гірший за мовчання.
fire, gone = ra.decide(at(2), DEFICIT, None)
fire, gone = ra.decide(at(3), OK, gone)
fire, gone = ra.decide(at(5), DEFICIT, gone)
check('уночі відкрилось і закрилось — вранці тиша', fire, False)
fire, gone = ra.decide(at(9, 5), DEFICIT, gone)
check('вранці все ще дефіцит — мовчимо', fire, False)

# 7. Кулдаун не вічний і рахується від ЛИСТА, а не від останньої перевірки.
fire, s = ra.decide(at(12), DEFICIT, None)
fire, s = ra.decide(at(13), OK, s)
check('перший лист пішов', fire, True)
sent_at = s['last_alert_at']
fire, s = ra.decide(at(13, 30), DEFICIT, s)
check('дефіцит не зсуває час листа', s['last_alert_at'], sent_at)

if FAILS:
    print('FAIL')
    for f in FAILS:
        print(' -', f)
    sys.exit(1)
print('OK: тести сигналу глибини пройдені')
