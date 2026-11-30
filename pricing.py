"""Собівартість і мінімальна ціна виставлення — один обчислювач на проєкт.

Був усередині `app.py`, тобто за залежністю від Flask: будь-який скрипт поза
вебом мусив або тягнути Flask, або переписувати формулу в себе. Друга копія
формули — та сама помилка, що з VWAP у `procurement_alerts` (див.
`docs/10_STAGE5_BRIEF_UA.md`), тому винесено сюди, а `app.py` імпортує звідси.

`ITEM_QUANTITY` — предмети, де один крафт дає дві штуки: собівартість за
одиницю вдвічі менша за собівартість крафту.
"""

from __future__ import annotations

ITEM_QUANTITY = {238017:2, 238016:2, 238018:2, 244708:2, 244714:2, 245776:2}


def _reagent_price(rank_value, region):
    """Собівартість реагенту з `reagents.<key>.<rank>`.

    Нова схема — `{"eu": N, "us": N}` (регіони різні, часом у рази: hide 07.08
    ЄС ~3600з проти US ~2300з). Старий скаляр (докод-міграційні дані,
    fixtures у тестах) лишається робочим — без region вважається спільним для
    обох регіонів, як і було до 20.08.2026.
    """
    if isinstance(rank_value, dict):
        if region and region in rank_value:
            return rank_value.get(region, 0) or 0
        # Регіон невідомий викликачу: чесний компроміс — не вгадувати,
        # а взяти вищий з двох (не занизити поріг виставлення).
        return max(rank_value.get('eu', 0) or 0, rank_value.get('us', 0) or 0)
    return rank_value or 0


def calc_min_prices(recipes, profit_margin=1000, region=None):
    r = recipes.get('reagents', {})

    def v(key, rank):
        return _reagent_price(r.get(key, {}).get(rank, 0), region)

    prices = {}
    for item in recipes.get('items', []):
        try:
            cost = eval(item['formula'], {"__builtins__": {}}, {
                'hide': v('hide', 'rank2'),
                'fin': v('fin', 'rank2'),
                'claw': v('claw', 'rank2'),
                'alloy': v('alloy', 'rank2'),
                'gemdust': v('gemdust', 'rank2'),
                'gemdust_r1': v('gemdust', 'rank1'),
                'lens': v('lens', 'rank2'),
                'lens_r1': v('lens', 'rank1'),
                'crystal': v('crystal', 'rank2'),
                'lotus': v('lotus', 'rank2'),
                'azeroot': v('azeroot', 'rank2'),
                'mun_ink': v('mun_ink', 'rank2'),
                'sie_ink': v('sie_ink', 'rank2'),
                'leather': v('leather', 'rank2'),
                'scale': v('scale', 'rank2'),
                'arc_bolt': v('arc_bolt', 'rank2'),
                'arc_bolt_r1': v('arc_bolt', 'rank1'),
                'sun_bolt': v('sun_bolt', 'rank2'),
                'sun_bolt_r1': v('sun_bolt', 'rank1'),
                'flora': v('flora', 'rank2'),
            })
            prices[item['id']] = {'cost': round(cost), 'min_price': round(cost) + profit_margin}
        except: prices[item['id']] = {'cost': 0, 'min_price': profit_margin}
    return prices
