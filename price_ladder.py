"""Драбина цін для реалмових аукціонів (Етап 1 плану).

Зберігаємо СИРІ значення, не похідні від собівартості: поріг
«скільки лотів нижче собівартість+800» рахується на льоту при аналізі,
інакше історія стає неперераховуваною при зміні recipes.json.

Одиниця виміру — ЮНІТ, не лот. Лот із quantity=3 дає три однакові юніти
за ціною buyout/quantity кожен.

d1/d2/d3/d5/d10 — ціна N-го найдешевшого юніта (маргінальна ціна на глибині N).
None, якщо юнітів менше за N.
cost10 — сумарна вартість 10 найдешевших юнітів (менше, якщо їх менше 10),
тримається окремо, щоб executable VWAP був точним, а не відновленим із маргіналів.

**Навіщо розріз по варіантах.** НЕ для ціноутворення: виставляння йде за
найнижчою ціною предмета незалежно від варіанту — рушій гри не вміє інакше,
а руками це зайва робота (рішення 2026-08-06). Розріз потрібен для аналізу
попиту: побачити, що один варіант розходиться, а інший накопичується в драбині.
Продажі TSM цього не покажуть ніколи — у `csvSales` немає bonus-ID (docs/08 §4.1).
Ціна для рішень — колонки d1..d10 самого рядка, по всіх лотах предмета.

Стат-варіант НЕ позначається однією парою ID на всіх предметах. Заміряно
2026-08-06 на 6 реалмах US (сирі bonus_lists з API):

| Предмет | ID варіантів |
|---|---|
| Clampers, Snippers, Quill, BS Hammer, LW Knife | 8952 / 8953 (+рідко 8862) |
| Skinning Knife, Pickaxe, Sickle | **8955 / 8956** |
| Hunter's Pack, Rolling Pin, Enchanter's Crystal | немає жодного |

Більшість лотів не має стат-ID узагалі — це базовий варіант, а не «немає даних».

Тому ключ будується **відніманням відомого шуму**, а не списком дозволених ID:
новий предмет (Multitool) чи нова пара ID потраплять у дані самі, а не зіллються
мовчки в одну драбину. Ціна помилки асиметрична: зайвий ключ видно, злиті ринки — ні.

Шум (заміряно там же): 12251/12253 присутні на кожному лоті; 12498–12502 — якість
крафту (docs/08 §2 називає її шумом; для profession tools колектор і так лишає
тільки Q5=12502).
"""

from __future__ import annotations

import json

DEPTHS = (1, 2, 3, 5, 10)
VWAP_DEPTH = 10

NOISE_BONUS_IDS = frozenset({12251, 12253}) | frozenset(range(12498, 12503))
BASE_VARIANT_KEY = 'base'


def _unit_price(buyout: int, quantity: int) -> int:
    """Ціна за одиницю. buyout у Blizzard API — сума за весь лот."""
    if quantity <= 1:
        return int(buyout)
    return int(buyout) // int(quantity)


def _qty(lot):
    """quantity=0 — це нуль, а не «поле відсутнє»: `or 1` тут дав би фантомний юніт."""
    q = lot.get('quantity')
    if q is None:
        return 1
    return int(q)


def _units(lots):
    """Розгортає лоти в упорядкований список ціни за юніт."""
    units = []
    for lot in lots:
        qty = _qty(lot)
        if qty <= 0:
            continue
        price = _unit_price(lot.get('buyout', 0), qty)
        if price <= 0:
            continue
        units.extend([price] * qty)
    units.sort()
    return units


def _median(units):
    n = len(units)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return units[mid]
    return (units[mid - 1] + units[mid]) // 2


def ladder(lots):
    """Драбина по набору лотів. Порожній набір -> усі глибини None."""
    units = _units(lots)
    out = {
        'lots': sum(1 for l in lots
                    if _qty(l) > 0 and _unit_price(l.get('buyout', 0), _qty(l)) > 0),
        'units': len(units),
        'min_price': units[0] if units else None,
        'median': _median(units),
        'cost10': sum(units[:VWAP_DEPTH]) if units else None,
    }
    for d in DEPTHS:
        out[f'd{d}'] = units[d - 1] if len(units) >= d else None
    return out


def variant_of(lot):
    """Ключ стат-варіанту: bonus_lists мінус відомий шум.

    'base' — стат-ID немає (більшість лотів). Кілька ID — через кому, за
    зростанням, щоб ключ був стабільним між циклами.
    """
    bonus = lot.get('bonus_lists') or ()
    stat = sorted(b for b in bonus if b not in NOISE_BONUS_IDS)
    return ','.join(str(b) for b in stat) if stat else BASE_VARIANT_KEY


def split_variants(lots):
    """Драбини окремо по кожному стат-варіанту.

    Драбина без розрізнення змішує два різні ринки й дає ціну, за якою
    нічого не виставиться (docs/09 «Чому по варіантах»).
    """
    buckets = {}
    for lot in lots:
        buckets.setdefault(variant_of(lot), []).append(lot)
    return {k: ladder(v) for k, v in sorted(buckets.items())}


def variants_json(lots):
    """None, коли ділити нічого: усі лоти в одному базовому варіанті.

    У такому разі розріз дослівно дублює колонки d1..d10 самого рядка.
    """
    v = split_variants(lots)
    if not v or set(v) == {BASE_VARIANT_KEY}:
        return None
    return json.dumps(v, separators=(',', ':'))
