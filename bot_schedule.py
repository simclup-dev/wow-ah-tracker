"""Розклад нагадувань (Етап 8.1 і 8.2) — чисті функції, без мережі й стану.

Правила з розмови 2026-08-06:

- **Тиша 01:00–09:00** за Києвом. Вночі не писати нічого; те, що мало прийти
  вночі, чекає до 09:00.
- **Таймер перевиставлення (8.1):** власник тисне кнопку → рівно через 4 години
  пінг. Сам таймер НЕ перезапускається: наступний відлік лише з кнопки.
- **Дні докрафту (8.2):** понеділок і п'ятниця — основний, **середа** — речі, що
  робляться окремо. Перший пінг о 09:00, далі кожні 30 хв, поки не буде реакції.
- Кнопка «Почав» глушить нагадування **до кінця дня**: докрафт займає майже весь
  день, і без цієї кнопки лишається або спам, або вісім разів «через годину».
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Europe/Kyiv')
QUIET_START = time(1, 0)
QUIET_END = time(9, 0)
REPOST_INTERVAL = timedelta(hours=4)
NUDGE_INTERVAL = timedelta(minutes=30)
SNOOZE_INTERVAL = timedelta(hours=1)
CRAFT_WEEKDAYS = {0: 'основний докрафт', 2: 'речі, що робляться окремо', 4: 'основний докрафт'}


def in_quiet_hours(moment: datetime) -> bool:
    return QUIET_START <= moment.timetz().replace(tzinfo=None) < QUIET_END


def shift_out_of_quiet(moment: datetime) -> datetime:
    """Переносить момент із нічної тиші на найближчу 09:00."""
    if not in_quiet_hours(moment):
        return moment
    return moment.replace(hour=QUIET_END.hour, minute=0, second=0, microsecond=0)


def repost_due_at(pressed: datetime) -> datetime:
    """Коли нагадати про перевиставлення. Нічний строк переїжджає на ранок."""
    return shift_out_of_quiet(pressed + REPOST_INTERVAL)


def craft_label(moment: datetime):
    """Що сьогодні за день докрафту, або None."""
    return CRAFT_WEEKDAYS.get(moment.weekday())


def first_nudge_at(moment: datetime) -> datetime:
    """Перший пінг дня докрафту — 09:00 місцевого."""
    return moment.replace(hour=QUIET_END.hour, minute=0, second=0, microsecond=0)


def next_nudge_at(moment: datetime, snoozed: bool = False) -> datetime:
    step = SNOOZE_INTERVAL if snoozed else NUDGE_INTERVAL
    return shift_out_of_quiet(moment + step)


def due_actions(now: datetime, state: dict) -> list[str]:
    """Що саме треба надіслати цієї хвилини: 'repost' і/або 'craft'.

    Стан читається, але не змінюється — рішення відокремлене від запису,
    інакше його не перевіриш.
    """
    actions = []

    if in_quiet_hours(now):
        return actions

    repost_due = state.get('repost_due')
    if repost_due and now >= datetime.fromisoformat(repost_due):
        actions.append('repost')

    if craft_label(now):
        day_key = now.strftime('%Y-%m-%d')
        day = (state.get('craft_days') or {}).get(day_key, {})
        status = day.get('status')
        if status in (None, 'pending'):
            due = day.get('next_nudge')
            due_at = datetime.fromisoformat(due) if due else first_nudge_at(now)
            if now >= due_at:
                actions.append('craft')

    return actions
