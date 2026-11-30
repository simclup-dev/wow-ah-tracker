"""Тести розкладу нагадувань (8.1, 8.2). Мережа й стан не потрібні."""

import sys
from datetime import datetime

import bot_schedule as bs

FAILS = []


def check(name, got, want):
    if got != want:
        FAILS.append(f"{name}: очікувалось {want!r}, отримано {got!r}")


def kyiv(s):
    return datetime.fromisoformat(s).replace(tzinfo=bs.TZ)


# 1. Нічна тиша: 01:00 включно, 09:00 вже ні.
check('00:30 не тиша', bs.in_quiet_hours(kyiv('2026-08-06 00:30')), False)
check('01:00 тиша', bs.in_quiet_hours(kyiv('2026-08-06 01:00')), True)
check('08:59 тиша', bs.in_quiet_hours(kyiv('2026-08-06 08:59')), True)
check('09:00 не тиша', bs.in_quiet_hours(kyiv('2026-08-06 09:00')), False)

# 2. Таймер 4 години; нічний строк переїжджає на 09:00, а не губиться.
check('вдень +4 год', bs.repost_due_at(kyiv('2026-08-06 14:00')), kyiv('2026-08-06 18:00'))
check('о 22:00 -> 02:00 -> ранок', bs.repost_due_at(kyiv('2026-08-06 22:00')), kyiv('2026-08-07 09:00'))
check('о 20:00 -> опівночі, ще не тиша', bs.repost_due_at(kyiv('2026-08-06 20:00')), kyiv('2026-08-07 00:00'))

# 3. Дні докрафту: пн, ср, пт — і різні за змістом.
check('понеділок', bs.craft_label(kyiv('2026-08-03 10:00')), 'основний докрафт')
check('середа', bs.craft_label(kyiv('2026-08-05 10:00')), 'речі, що робляться окремо')
check('п\'ятниця', bs.craft_label(kyiv('2026-08-07 10:00')), 'основний докрафт')
check('вівторок — нічого', bs.craft_label(kyiv('2026-08-04 10:00')), None)
check('неділя — нічого', bs.craft_label(kyiv('2026-08-09 10:00')), None)

# 4. Пінги дня докрафту: перший о 09:00, далі кожні 30 хв, «через годину» — годину.
check('перший пінг', bs.first_nudge_at(kyiv('2026-08-05 09:14')), kyiv('2026-08-05 09:00'))
check('наступний через 30 хв', bs.next_nudge_at(kyiv('2026-08-05 09:00')), kyiv('2026-08-05 09:30'))
check('відкладено на годину', bs.next_nudge_at(kyiv('2026-08-05 09:00'), snoozed=True), kyiv('2026-08-05 10:00'))

# 5. due_actions: таймер спрацьовує, коли час настав.
state = {'repost_due': kyiv('2026-08-04 14:00').isoformat()}
check('до строку мовчимо', bs.due_actions(kyiv('2026-08-04 13:59'), state), [])
check('після строку — пінг', bs.due_actions(kyiv('2026-08-04 14:00'), state), ['repost'])
check('вночі мовчимо навіть якщо строк минув',
      bs.due_actions(kyiv('2026-08-05 03:00'), state), [])

# 6. День докрафту: до 09:00 тиша, о 09:00 пінг.
check('середа 08:30 — тиша (нічна межа)', bs.due_actions(kyiv('2026-08-05 08:30'), {}), [])
check('середа 09:00 — пінг', bs.due_actions(kyiv('2026-08-05 09:00'), {}), ['craft'])
check('вівторок 09:00 — нічого', bs.due_actions(kyiv('2026-08-04 09:00'), {}), [])

# 7. Кнопки глушать: «почав» і «зроблено» — до кінця дня, «через годину» — на годину.
started = {'craft_days': {'2026-08-05': {'status': 'started'}}}
check('після «Почав» мовчимо весь день', bs.due_actions(kyiv('2026-08-05 15:00'), started), [])
done = {'craft_days': {'2026-08-05': {'status': 'done'}}}
check('після «Зроблено» мовчимо', bs.due_actions(kyiv('2026-08-05 15:00'), done), [])
snoozed = {'craft_days': {'2026-08-05': {'status': 'pending',
                                         'next_nudge': kyiv('2026-08-05 10:00').isoformat()}}}
check('до відкладеного часу мовчимо', bs.due_actions(kyiv('2026-08-05 09:45'), snoozed), [])
check('після відкладеного — пінг', bs.due_actions(kyiv('2026-08-05 10:00'), snoozed), ['craft'])

# 8. Наступний день починається з чистого аркуша, а не з учорашнього «done».
check('п\'ятниця не успадковує статус середи',
      bs.due_actions(kyiv('2026-08-07 09:00'), done), ['craft'])

# 9. Обидва нагадування можуть збігтися — жодне не з'їдає інше.
both = {'repost_due': kyiv('2026-08-05 09:00').isoformat(),
        'craft_days': {'2026-08-05': {'status': 'pending'}}}
check('таймер і день докрафту разом', bs.due_actions(kyiv('2026-08-05 09:00'), both),
      ['repost', 'craft'])

if FAILS:
    print('FAIL')
    for f in FAILS:
        print(' -', f)
    sys.exit(1)
print('OK: тести розкладу пройдені')
