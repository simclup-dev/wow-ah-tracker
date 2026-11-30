from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
import requests
import json
import sqlite3
import os
import re
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from dotenv import load_dotenv
import alert_policy
from notifier import check_and_notify
from price_ladder import DEPTHS, ladder, variants_json

load_dotenv(BASE_DIR / '.env')

CLIENT_ID = os.getenv('BNET_CLIENT_ID')
CLIENT_SECRET = os.getenv('BNET_CLIENT_SECRET')

DB_PATH = BASE_DIR / 'ah_data.db'
ITEMS_PATH = BASE_DIR / 'items.json'
DECOR_ITEMS_PATH = BASE_DIR / 'decor_items.json'
DECOR_REAGENTS_PATH = BASE_DIR / 'decor_reagents.json'
TOOLS_REAGENTS_PATH = BASE_DIR / 'tools_reagents.json'
PROCUREMENT_RESOURCES_PATH = BASE_DIR / 'procurement_resources.json'

Q5_BONUS_ID = 12502
# Якості нижче Q5 — шум: власник продає тільки Q5, дешевші лоти ні на що не
# впливають (рішення 2026-08-06). Лот без жодного ID якості не відкидаємо —
# у частини предметів якості немає взагалі.
LOWER_QUALITY_BONUS_IDS = frozenset({12498, 12499, 12500, 12501})
API_ATTEMPTS = 3
API_RETRY_DELAY_SECONDS = 1
TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
ACTIVE_RUN_ID = None

LUMBER_WORDS = re.compile(r'\b(lumber|log|logs|plank|planks|timber|vellum)\b', re.IGNORECASE)


def utc_now_str():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def http_date_to_utc(value):
    """'Wed, 06 Aug 2026 14:00:00 GMT' -> '2026-08-06 14:00:00'. None, якщо не розібрали."""
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def load_fetch_state():
    """{source: (last_modified_http, last_modified_utc)} — для If-Modified-Since."""
    conn = sqlite3.connect(DB_PATH, timeout=30)
    rows = conn.execute(
        'SELECT source, last_modified_http, last_modified_utc FROM fetch_state'
    ).fetchall()
    conn.close()
    return {r[0]: (r[1], r[2]) for r in rows}


def save_fetch_state(entries):
    """entries: список (source, last_modified_http, last_modified_utc, status)."""
    if not entries:
        return
    conn = sqlite3.connect(DB_PATH, timeout=30)
    now = utc_now_str()
    conn.executemany(
        '''INSERT INTO fetch_state
             (source, last_modified_http, last_modified_utc, last_fetch_utc, last_status)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(source) DO UPDATE SET
             last_modified_http=COALESCE(excluded.last_modified_http, fetch_state.last_modified_http),
             last_modified_utc =COALESCE(excluded.last_modified_utc,  fetch_state.last_modified_utc),
             last_fetch_utc    =excluded.last_fetch_utc,
             last_status       =excluded.last_status''',
        [(s, lm_http, lm_utc, now, status) for s, lm_http, lm_utc, status in entries]
    )
    conn.commit()
    conn.close()


def start_run():
    global ACTIVE_RUN_ID
    conn = sqlite3.connect(DB_PATH, timeout=30)
    cur = conn.execute(
        'INSERT INTO collector_runs (started_utc, status) VALUES (?, ?)',
        (utc_now_str(), 'running')
    )
    run_id = cur.lastrowid
    conn.commit()
    conn.close()
    ACTIVE_RUN_ID = run_id
    return run_id


def finish_run(run_id, **counters):
    """Прогін фіксується завжди — навіть коли всі реалми віддали 304 і рядків нема.

    Саме тому безперервність рахується звідси, а не з `prices`: порожній цикл
    при `If-Modified-Since` — це норма, а не простій.
    """
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute(
        '''UPDATE collector_runs SET finished_utc=?, status=?, realms_polled=?,
             realms_modified=?, realms_failed=?, rows_written=?,
             commodities_modified=?, missing_last_modified=?
           WHERE id=?''',
        (utc_now_str(), counters.get('status', 'ok'), counters.get('realms_polled', 0),
         counters.get('realms_modified', 0), counters.get('realms_failed', 0),
         counters.get('rows_written', 0), counters.get('commodities_modified', 0),
         counters.get('missing_last_modified', 0), run_id)
    )
    conn.commit()
    conn.close()
    global ACTIVE_RUN_ID
    if ACTIVE_RUN_ID == run_id:
        ACTIVE_RUN_ID = None


def get_json(url, *, headers, params=None, timeout):
    """Надійно читає JSON з Blizzard API.

    Короткі збої API інколи дають порожнє тіло навіть з HTTP 200. Один такий
    збій не повинен обривати весь цикл на 175 реалмах. 304 тут є коректною
    відповіддю для запитів з If-Modified-Since і повертається без JSON.
    """
    response = None
    for attempt in range(1, API_ATTEMPTS + 1):
        try:
            response = requests.get(
                url,
                headers=headers,
                params=params,
                timeout=timeout,
            )
            if response.status_code == 304:
                return response, None
            if response.status_code == 200:
                try:
                    return response, response.json()
                except ValueError as exc:
                    reason = f"HTTP 200, некоректний JSON ({exc})"
            else:
                reason = f"HTTP {response.status_code}"
        except Exception as exc:
            reason = f"мережева помилка ({exc})"
            response = None

        retryable = (
            response is None
            or response.status_code == 200
            or response.status_code in TRANSIENT_HTTP_STATUSES
        )
        if not retryable or attempt == API_ATTEMPTS:
            print(f"  Blizzard API: {reason}; спроба {attempt}/{API_ATTEMPTS}")
            return response, None

        print(f"  Blizzard API: {reason}; повтор через {API_RETRY_DELAY_SECONDS}с "
              f"({attempt}/{API_ATTEMPTS})")
        time.sleep(API_RETRY_DELAY_SECONDS)

    return response, None

def get_token():
    response = None
    for attempt in range(1, API_ATTEMPTS + 1):
        try:
            response = requests.post(
                'https://oauth.battle.net/token',
                auth=(CLIENT_ID, CLIENT_SECRET),
                data={'grant_type': 'client_credentials'},
                timeout=10,
            )
            if response.status_code == 200:
                token = response.json().get('access_token')
                if token:
                    return token
                reason = 'HTTP 200, у OAuth-відповіді немає access_token'
            else:
                reason = f'HTTP {response.status_code}'
        except Exception as exc:
            reason = f'мережева помилка ({exc})'
            response = None

        retryable = (
            response is None
            or response.status_code == 200
            or response.status_code in TRANSIENT_HTTP_STATUSES
        )
        if not retryable or attempt == API_ATTEMPTS:
            raise RuntimeError(
                f'Не вдалося отримати OAuth token: {reason}; '
                f'спроба {attempt}/{API_ATTEMPTS}'
            )
        print(f'  OAuth: {reason}; повтор через {API_RETRY_DELAY_SECONDS}с '
              f'({attempt}/{API_ATTEMPTS})')
        time.sleep(API_RETRY_DELAY_SECONDS)

    raise RuntimeError('Не вдалося отримати OAuth token')

def init_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS realms (
        id INTEGER PRIMARY KEY,
        region TEXT,
        name TEXT,
        total_auctions INTEGER DEFAULT 0,
        last_updated TEXT,
        tier TEXT
    )''')
    # Усі назви зв'язаної групи: один аукціон — кілька імен. Без цього реалм,
    # який у групі не перший, неможливо знайти за власною назвою.
    c.execute('''CREATE TABLE IF NOT EXISTS realm_names (
        realm_id INTEGER NOT NULL,
        region TEXT NOT NULL,
        name TEXT NOT NULL,
        PRIMARY KEY (region, name)
    )''')
    c.execute('CREATE INDEX IF NOT EXISTS idx_realm_names_realm ON realm_names(realm_id)')
    # tier колись додали живій БД вручну, а в CREATE TABLE не занесли:
    # на чистій БД save_results падав. Аддитивно доводимо схему до факту.
    if 'tier' not in {row[1] for row in c.execute('PRAGMA table_info(realms)')}:
        c.execute('ALTER TABLE realms ADD COLUMN tier TEXT')
    c.execute('''CREATE TABLE IF NOT EXISTS prices (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        realm_id INTEGER,
        item_id INTEGER,
        min_price INTEGER,
        quantity INTEGER,
        num_auctions INTEGER,
        timestamp TEXT
    )''')
    # Драбина цін (Етап 1). Колонки додаються аддитивно: старі консюмери
    # (app.py, notifier.py, healthcheck.py) читають лише іменовані старі колонки.
    existing = {row[1] for row in c.execute('PRAGMA table_info(prices)')}
    for col in [f'd{d}' for d in DEPTHS] + ['median_price', 'cost10']:
        if col not in existing:
            c.execute(f'ALTER TABLE prices ADD COLUMN {col} INTEGER')
    if 'variants_json' not in existing:
        c.execute('ALTER TABLE prices ADD COLUMN variants_json TEXT')
    # Етап 2a: `timestamp` = час ПОДІЇ (Last-Modified від Blizzard),
    # `fetched_at` = коли ми записали. Два різні часи мусять бути видимі окремо,
    # інакше дані до і після переходу змішуються мовчки.
    if 'fetched_at' not in existing:
        c.execute('ALTER TABLE prices ADD COLUMN fetched_at TEXT')
    c.execute('CREATE INDEX IF NOT EXISTS idx_prices_realm_item ON prices(realm_id, item_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_prices_timestamp ON prices(timestamp)')
    c.execute('''CREATE TABLE IF NOT EXISTS commodity_prices (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        region TEXT,
        item_id INTEGER,
        min_price INTEGER,
        quantity INTEGER,
        timestamp TEXT
    )''')
    c.execute('CREATE INDEX IF NOT EXISTS idx_commodity_region_item ON commodity_prices(region, item_id)')
    # ALTER мусить іти ПІСЛЯ CREATE своєї таблиці: на чистій БД інакше падає.
    if 'fetched_at' not in {row[1] for row in c.execute('PRAGMA table_info(commodity_prices)')}:
        c.execute('ALTER TABLE commodity_prices ADD COLUMN fetched_at TEXT')
    c.execute('''CREATE TABLE IF NOT EXISTS commodity_depth (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        region TEXT NOT NULL,
        item_id INTEGER NOT NULL,
        unit_price INTEGER NOT NULL,
        quantity INTEGER NOT NULL,
        timestamp TEXT NOT NULL
    )''')
    c.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_commodity_depth_unique
                 ON commodity_depth(region, item_id, timestamp, unit_price)''')
    c.execute('''CREATE INDEX IF NOT EXISTS idx_commodity_depth_lookup
                 ON commodity_depth(region, item_id, timestamp)''')
    c.execute('''CREATE TABLE IF NOT EXISTS fetch_state (
        source TEXT PRIMARY KEY,
        last_modified_http TEXT,
        last_modified_utc TEXT,
        last_fetch_utc TEXT,
        last_status INTEGER
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS collector_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_utc TEXT,
        finished_utc TEXT,
        status TEXT,
        realms_polled INTEGER DEFAULT 0,
        realms_modified INTEGER DEFAULT 0,
        realms_failed INTEGER DEFAULT 0,
        rows_written INTEGER DEFAULT 0,
        commodities_modified INTEGER DEFAULT 0,
        missing_last_modified INTEGER DEFAULT 0
    )''')
    c.execute('CREATE INDEX IF NOT EXISTS idx_runs_started ON collector_runs(started_utc)')
    conn.commit()
    conn.close()

def get_realms(token, region):
    namespace = f'dynamic-{region}'
    base_url = f'https://{region}.api.blizzard.com'
    r, index_data = get_json(
        f'{base_url}/data/wow/connected-realm/index',
        headers={'Authorization': f'Bearer {token}'},
        params={'namespace': namespace},
        timeout=10
    )
    if index_data is None:
        status = r.status_code if r is not None else 0
        raise RuntimeError(
            f"Не вдалося отримати індекс реалмів {region.upper()} (HTTP {status})"
        )
    realm_links = index_data.get('connected_realms', [])
    realms = []
    for link in realm_links:
        href = link['href']
        realm_id = int(href.split('/connected-realm/')[1].split('?')[0])
        r2, data = get_json(
            href,
            headers={'Authorization': f'Bearer {token}'},
            timeout=10
        )
        if data is None:
            status = r2.status_code if r2 is not None else 0
            raise RuntimeError(
                f"Не вдалося отримати реалм {realm_id} {region.upper()} (HTTP {status})"
            )
        realm_list = data.get('realms', [])
        # Зв'язаний реалм — це ГРУПА реалмів зі спільним аукціоном. Раніше
        # бралася лише перша назва, і реалм, який у групі не перший, зникав
        # з-під власного імені: Zangarmarsh лежав як «Hellscream», Blackhand
        # (EU) як «Echsenkessel». Обидва в маршруті — тобто сторінка
        # показувала порожньо там, де дані насправді були.
        names = []
        for entry in realm_list:
            name_data = entry.get('name', {})
            names.append(name_data.get('en_US', str(realm_id))
                         if isinstance(name_data, dict) else str(name_data))
        name = names[0] if names else str(realm_id)
        pop = data.get('population', {})
        tier = pop.get('name', {}).get('en_US', '') if isinstance(pop, dict) else ''
        realms.append({'id': realm_id, 'name': name, 'names': names,
                       'region': region, 'tier': tier})
        time.sleep(0.1)
    return realms

def fetch_auctions(token, region, realm_id, q5_item_ids, any_item_ids, if_modified_since=None):
    """-> (results, total, last_modified_http, status).

    status 304 означає «дані не змінилися» — це УСПІХ, а не збій: писати нічого
    не треба. results у такому разі None.
    """
    namespace = f'dynamic-{region}'
    base_url = f'https://{region}.api.blizzard.com'
    headers = {'Authorization': f'Bearer {token}'}
    if if_modified_since:
        headers['If-Modified-Since'] = if_modified_since
    try:
        r, data = get_json(
            f'{base_url}/data/wow/connected-realm/{realm_id}/auctions',
            headers=headers,
            params={'namespace': namespace},
            timeout=30
        )
        if r is None:
            return None, 0, None, 0
        if r.status_code == 304:
            return None, 0, if_modified_since, 304
        if r.status_code != 200:
            return None, 0, None, r.status_code
        if data is None:
            return None, 0, None, 0
        last_modified = r.headers.get('Last-Modified')
        auctions = data.get('auctions', [])
        total = len(auctions)
        results = {}
        all_tracked = q5_item_ids | any_item_ids
        for a in auctions:
            item = a.get('item', {})
            item_id = item.get('id')
            if item_id not in all_tracked:
                continue
            buyout = a.get('buyout', 0)
            if buyout == 0:
                continue
            bonus_lists = item.get('bonus_lists', []) or []
            # Q5 фільтр тільки для profession tools
            if item_id in q5_item_ids:
                if Q5_BONUS_ID not in bonus_lists:
                    continue
            elif LOWER_QUALITY_BONUS_IDS.intersection(bonus_lists):
                # решта предметів: відкидаємо явно нижчі якості
                continue
            if item_id not in results:
                results[item_id] = {'prices': [], 'quantity': 0, 'lots': []}
            results[item_id]['prices'].append(buyout)
            results[item_id]['quantity'] += a.get('quantity', 1)
            # Сирі лоти для драбини: без них ціни, за які вже заплачено запитом,
            # викидаються кожні 3 години.
            results[item_id]['lots'].append({
                'buyout': buyout,
                'quantity': a.get('quantity', 1),
                'bonus_lists': item.get('bonus_lists', []),
            })
        return results, total, last_modified, 200
    except Exception as e:
        print(f"  Помилка: {e}")
        return None, 0, None, 0

def save_realm_names(region, realms):
    """Усі назви кожної зв'язаної групи -> `realm_names`.

    Група реалмів ділить один аукціон, але в `realms` лежить лише перша назва.
    Пошук за іменем персонажевого реалму без цієї таблиці дає порожньо —
    саме так зникали Zangarmarsh (US) і Blackhand (EU), обидва в маршруті.
    """
    rows = [(realm['id'], region, name)
            for realm in realms for name in realm.get('names') or [realm['name']]]
    if not rows:
        return
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.executemany(
        'INSERT OR REPLACE INTO realm_names (realm_id, region, name) VALUES (?, ?, ?)',
        rows)
    conn.commit()
    conn.close()


def save_results(realm_id, region, realm_name, results, total_auctions, timestamp, tier='',
                 fetched_at=None):
    fetched_at = fetched_at or utc_now_str()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    c = conn.cursor()
    c.execute('''INSERT OR REPLACE INTO realms (id, region, name, total_auctions, last_updated, tier)
                 VALUES (?, ?, ?, ?, ?, ?)''',
              (realm_id, region, str(realm_name), total_auctions, timestamp, tier))
    for item_id, data in results.items():
        prices = sorted(data['prices'])
        min_price = prices[0] if prices else 0
        lots = data.get('lots', [])
        lad = ladder(lots)
        c.execute('''INSERT INTO prices (realm_id, item_id, min_price, quantity, num_auctions, timestamp,
                                         d1, d2, d3, d5, d10, median_price, cost10, variants_json,
                                         fetched_at)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                  (realm_id, item_id, min_price, data['quantity'], len(prices), timestamp,
                   lad['d1'], lad['d2'], lad['d3'], lad['d5'], lad['d10'],
                   lad['median'], lad['cost10'], variants_json(lots), fetched_at))
    written = len(results)
    conn.commit()
    conn.close()
    return written

def fetch_commodities(token, region, item_ids, depth_item_ids=None, if_modified_since=None):
    """-> (results, last_modified_http, status). 304 -> results None, писати нічого."""
    base_url = f'https://{region}.api.blizzard.com'
    namespace = f'dynamic-{region}'
    depth_item_ids = set(depth_item_ids or ())
    headers = {'Authorization': f'Bearer {token}'}
    if if_modified_since:
        headers['If-Modified-Since'] = if_modified_since

    try:
        r, data = get_json(
            f'{base_url}/data/wow/auctions/commodities',
            headers=headers,
            params={'namespace': namespace},
            timeout=60
        )
        if r is None:
            return None, None, 0
        if r.status_code == 304:
            return None, if_modified_since, 304
        if r.status_code != 200:
            print(f"  Commodities {region.upper()} помилка: {r.status_code}")
            return None, None, r.status_code
        if data is None:
            return None, None, 0

        last_modified = r.headers.get('Last-Modified')
        auctions = data.get('auctions', [])
        results = {}

        for a in auctions:
            item_id = a['item']['id']
            if item_id not in item_ids:
                continue

            price = a.get('unit_price', 0)
            qty = a.get('quantity', 1)

            if price <= 0 or qty <= 0:
                continue

            if item_id not in results:
                results[item_id] = {
                    'min_price': price,
                    'quantity': 0,
                }
            elif price < results[item_id]['min_price']:
                results[item_id]['min_price'] = price

            results[item_id]['quantity'] += qty

            if item_id in depth_item_ids:
                levels = results[item_id].setdefault('levels', {})
                levels[price] = levels.get(price, 0) + qty

        return results, last_modified, 200

    except Exception as e:
        print(f"  Commodities {region.upper()} помилка: {e}")
        return None, None, 0

def save_commodities(region, results, timestamp, fetched_at=None):
    fetched_at = fetched_at or utc_now_str()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    c = conn.cursor()

    for item_id, data in results.items():
        c.execute(
            '''INSERT INTO commodity_prices
               (region, item_id, min_price, quantity, timestamp, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?)''',
            (
                region,
                item_id,
                data['min_price'],
                data['quantity'],
                timestamp,
                fetched_at,
            )
        )

        levels = data.get('levels', {})
        if levels:
            c.executemany(
                '''INSERT OR REPLACE INTO commodity_depth
                   (region, item_id, unit_price, quantity, timestamp)
                   VALUES (?, ?, ?, ?, ?)''',
                [
                    (region, item_id, price, quantity, timestamp)
                    for price, quantity in levels.items()
                ]
            )

    conn.commit()
    conn.close()

def _main(notify=True):
    print(f"=== Collector старт: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===")

    with open(ITEMS_PATH) as f:
        items = json.load(f)
    q5_item_ids = set(item['id'] for item in items if item['id'])

    # Декор і його реагенти поставлені на ПАУЗУ 2026-08-06: власник декор не
    # крафтить і не планує, а купівлю по ньому все одно не видно — це просто
    # дані. Списки не видалені: щоб увімкнути назад, постав у settings.json
    # "collect_decor": true. Вимкнення знімає ~78 предметів із реалмових
    # запитів і ~179 позицій із commodities.
    with open(BASE_DIR / 'settings.json') as f:
        collect_decor = bool(json.load(f).get('collect_decor', False))

    with open(DECOR_ITEMS_PATH) as f:
        decor_items = json.load(f)
    decor_item_ids = set(item['id'] for item in decor_items if item['id'])

    with open(DECOR_REAGENTS_PATH) as f:
        reagents = json.load(f)
    reagent_ids = set(
        r['id'] for r in reagents
        if r['id'] and not LUMBER_WORDS.search(r['name'])
    )

    if not collect_decor:
        decor_item_ids = set()
        reagent_ids = set()

    with open(TOOLS_REAGENTS_PATH) as f:
        tools_reagents = json.load(f)
    tools_reagent_ids = set(r['id'] for r in tools_reagents if r['id'])

    with open(PROCUREMENT_RESOURCES_PATH) as f:
        procurement_resources = json.load(f)
    procurement_resource_ids = set(
        r['id'] for r in procurement_resources if r.get('id')
    )

    any_item_ids = (
        decor_item_ids
        | reagent_ids
        | tools_reagent_ids
        | procurement_resource_ids
    )
    item_ids = q5_item_ids  # для сумісності з notifier
    print(f"Prof tools (Q5): {len(q5_item_ids)}, Decor: {len(decor_item_ids)}, Decor reagents: {len(reagent_ids)}, Tools reagents: {len(tools_reagent_ids)}, Procurement: {len(procurement_resource_ids)}"
          + ("" if collect_decor else "  [декор на паузі: settings.collect_decor=false]"))

    init_db()
    # Ловить правки recipes.json повз UI (руками, скриптом, rsync).
    # Без змін — без запису, тож викликати щопівгодини безпечно.
    try:
        import cost_basis
        cost_basis.init_cost_tables()
        if cost_basis.snapshot_if_changed('collector'):
            print('Собівартість змінилась — записано датований знімок')
    except Exception as exc:
        print(f'cost snapshot failed: {exc}')
    run_id = start_run()
    token = get_token()
    fetched_at = utc_now_str()
    state = load_fetch_state()

    total_realms = 0
    total_found = 0
    polled = failed = modified = rows_written = commodities_modified = 0
    missing_lm = 0
    state_updates = []

    for region in ['eu', 'us']:
        print(f"\n--- Отримуємо реалми {region.upper()} ---")
        realms = get_realms(token, region)
        print(f"Знайдено реалмів: {len(realms)}")
        save_realm_names(region, realms)

        for i, realm in enumerate(realms):
            print(f"[{i+1}/{len(realms)}] {region.upper()} {realm['name']} (id={realm['id']})...", end=' ', flush=True)

            if i > 0 and i % 50 == 0:
                token = get_token()

            source = f"{region}:{realm['id']}"
            ims = state.get(source, (None, None))[0]
            results, total, lm_http, status = fetch_auctions(
                token, region, realm['id'], q5_item_ids, any_item_ids, if_modified_since=ims
            )
            polled += 1

            if status == 304:
                print("без змін")
                state_updates.append((source, None, None, 304))
                continue

            if results is None:
                print(f"пропущено (HTTP {status})")
                failed += 1
                state_updates.append((source, None, None, status))
                continue

            event_ts = http_date_to_utc(lm_http)
            if event_ts is None:
                # Без Last-Modified часом події лишається момент запиту — але це
                # має бути видно в лічильнику, а не мовчазним підміном.
                missing_lm += 1
                event_ts = fetched_at

            found = sum(len(v['prices']) for v in results.values())
            total_found += found
            rows_written += save_results(
                realm['id'], region, realm['name'], results, total, event_ts,
                realm.get('tier', ''), fetched_at=fetched_at
            )
            state_updates.append((source, lm_http, http_date_to_utc(lm_http), 200))
            print(f"АГ={total}, Q5 лотів={found}, дані від {event_ts}")
            total_realms += 1
            modified += 1
            time.sleep(0.2)

        # Commodities для цього регіону — один запит після всіх реалмів
        print(f"\n--- Commodities {region.upper()} ---")
        commodity_ids = reagent_ids | tools_reagent_ids | procurement_resource_ids
        source = f"{region}:commodities"
        ims = state.get(source, (None, None))[0]
        commodity_results, lm_http, status = fetch_commodities(
            token,
            region,
            commodity_ids,
            procurement_resource_ids,
            if_modified_since=ims
        )
        if status == 304:
            print("Commodities без змін")
            state_updates.append((source, None, None, 304))
        elif commodity_results is None:
            print(f"Commodities пропущено (HTTP {status})")
            failed += 1
            state_updates.append((source, None, None, status))
        else:
            event_ts = http_date_to_utc(lm_http)
            if event_ts is None:
                missing_lm += 1
                event_ts = fetched_at
            save_commodities(region, commodity_results, event_ts, fetched_at=fetched_at)
            state_updates.append((source, lm_http, http_date_to_utc(lm_http), 200))
            commodities_modified += 1
            print(f"Знайдено commodity items: {len(commodity_results)} / {len(commodity_ids)}, дані від {event_ts}")

    save_fetch_state(state_updates)
    run_status = 'ok' if failed == 0 else 'degraded'
    finish_run(run_id, status=run_status, realms_polled=polled, realms_modified=modified,
               realms_failed=failed, rows_written=rows_written,
               commodities_modified=commodities_modified, missing_last_modified=missing_lm)

    print(f"\n=== Готово! Опитано: {polled}, оновилось: {modified}, збоїв: {failed}, "
          f"рядків: {rows_written}, Q5 лотів: {total_found} ===")

    # Telegram алерти
    with open(BASE_DIR / 'settings.json') as f:
        settings = json.load(f)
    with open(BASE_DIR / 'recipes.json') as f:
        recipes = json.load(f)

    if not notify:
        print("Алерти пропущено (--no-notify)")
        return

    from app import calc_min_prices
    profit_margin = settings.get('profit_margin', 1000)
    threshold = settings.get('alert_threshold', 5)
    # EU і US мають різну собівартість реагентів (reagents.<key>.<rank> =
    # {"eu": N, "us": N} з 20.08.2026) — спільний поріг для обох регіонів
    # давав фальшивий passing-алерт для того, чий регіон не збігався з
    # останньою фіксацією ціни в боті.
    min_prices_by_region = {
        'eu': calc_min_prices(recipes, profit_margin, region='eu'),
        'us': calc_min_prices(recipes, profit_margin, region='us'),
    }
    # timestamp більше не передаємо: після Етапу 2a він подієвий і в кожного
    # реалму свій, тож notifier сам бере останній зріз кожного реалму.
    # Реалмові сповіщення вимкнені 04.09 на прохання власника (не користується).
    # Не рахуємо їх узагалі: інакше `notifier_state.json` тихо їхав би далі, і
    # після вмикання перший лист прийшов би від застарілої бази.
    realm_block = alert_policy.blocked('realm_passing')
    if realm_block:
        print(f'Реалмові сповіщення пропущено — {realm_block}')
    else:
        check_and_notify(min_prices_by_region, item_ids, threshold)


def main(notify=True):
    """Закриває журнал прогону навіть при неочікуваному винятку колектора."""
    try:
        return _main(notify=notify)
    except Exception:
        if ACTIVE_RUN_ID is not None:
            finish_run(ACTIVE_RUN_ID, status='failed')
        raise

if __name__ == '__main__':
    main(notify='--no-notify' not in sys.argv)
