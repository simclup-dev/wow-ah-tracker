"""Єдине правило, кому і коли можна писати в Telegram.

Причина існування: до 2026-09-04 кожен скрипт кликав `send_telegram` напряму,
тож домовленість «тиша 01:00–09:00» діяла лише для нагадувань бота, а алерти
йшли 24/7. Правило було в коді — просто не в тому місці, де шлють листи.

Правило тиші НЕ дублюється тут: воно живе в `bot_schedule` і імпортується.
Друга копія правила переживає виправлення першої.

Канали:
  procurement   — нагоди закупівлі реагентів (ціни)
  restock       — глибина реагента з'явилась (теж про закупівлю)
  realm_passing — реалми: «стало прохідних N» (сервери). Вимкнено 04.09 на
                  рішення власника: не використовується.
  craft         — нагадування бота про докрафт (Пн/Ср/Пт). Вимкнено 24.10:
                  власник зайнятий іншим проєктом.
  infra         — падіння колектора й здоров'я даних. За замовчуванням ПОЗА
                  тишею: тихо загублене «колектор помер» означає ранок без
                  даних, і це гірше за розбудити.

Тиша не просто глушить лист — виклик гаситься ДО зміни стану алертів
(див. `procurement_alerts.run_opportunity_check`), інакше нічний перехід
«ціна впала» був би витрачений на повідомлення, якого ніхто не бачив, і вранці
сигнал уже не спрацював би.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import bot_schedule as sched

BASE_DIR = Path(__file__).resolve().parent
POLICY_PATH = BASE_DIR / 'alert_policy.json'

DEFAULTS = {
    'procurement': {'enabled': True, 'quiet_hours': True},
    'restock': {'enabled': True, 'quiet_hours': True},
    'realm_passing': {'enabled': False, 'quiet_hours': True},
    'craft': {'enabled': True, 'quiet_hours': True},
    'infra': {'enabled': True, 'quiet_hours': False},
}


def policy() -> dict:
    """Дефолти, перекриті файлом. Зіпсований файл не мовчить — кидає."""
    if POLICY_PATH.exists():
        channels = json.loads(POLICY_PATH.read_text(encoding='utf-8')).get('channels', {})
    else:
        channels = {}
    return {name: {**rules, **channels.get(name, {})}
            for name, rules in DEFAULTS.items()}


def now_local() -> datetime:
    return datetime.now(sched.TZ)


def blocked(channel: str, moment: datetime | None = None) -> str | None:
    """None — писати можна. Інакше причина рядком, щоб вона лягла в лог.

    Невідомий канал блокується: нове місце відправки має бути названим, а не
    протекти повз політику мовчки.
    """
    rules = policy().get(channel)
    if rules is None:
        return f'невідомий канал {channel!r}'
    if not rules['enabled']:
        return f'канал {channel} вимкнено'
    if rules['quiet_hours'] and sched.in_quiet_hours(moment or now_local()):
        return (f'нічна тиша {sched.QUIET_START:%H:%M}–{sched.QUIET_END:%H:%M} '
                f'Europe/Kyiv')
    return None
