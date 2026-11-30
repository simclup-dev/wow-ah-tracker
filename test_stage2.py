"""Негативні тести Етапу 2 — умовні запити, час події, безперервність.

Запуск на Oracle: venv/bin/python test_stage2.py
Мережа не потрібна: requests підмінений.
"""

import sqlite3
import sys
import tempfile
import types
from pathlib import Path

import collector
import healthcheck

FAILS = []


def check(name, got, want):
    if got != want:
        FAILS.append(f"{name}: очікувалось {want!r}, отримано {got!r}")


def check_true(name, cond, hint=''):
    if not cond:
        FAILS.append(f"{name}: умова не виконалась {hint}")


class FakeResp:
    def __init__(self, status, headers=None, payload=None):
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload or {}

    def json(self):
        return self._payload


class BadJsonResp(FakeResp):
    def json(self):
        raise ValueError('порожня відповідь')


LM = 'Wed, 06 Aug 2026 14:00:00 GMT'
PAYLOAD = {'auctions': [
    {'item': {'id': 100, 'bonus_lists': [12502]}, 'buyout': 500, 'quantity': 1},
    {'item': {'id': 100, 'bonus_lists': [12502, 8952]}, 'buyout': 900, 'quantity': 1},
]}

tmp = Path(tempfile.mkdtemp()) / 'stage2.db'
collector.DB_PATH = tmp
collector.init_db()

# 1. Розбір HTTP-дати.
check('http_date_to_utc', collector.http_date_to_utc(LM), '2026-08-06 14:00:00')
check('http_date_to_utc сміття', collector.http_date_to_utc('не дата'), None)
check('http_date_to_utc порожньо', collector.http_date_to_utc(None), None)

# 2. 304 — це успіх «без змін», а не збій: нічого не пишемо.
collector.requests = types.SimpleNamespace(get=lambda *a, **k: FakeResp(304))
res, total, lm, status = collector.fetch_auctions('tok', 'us', 1, {100}, set(),
                                                  if_modified_since=LM)
check('304 status', status, 304)
check('304 results', res, None)
check('304 повертає той самий last_modified', lm, LM)

# 3. If-Modified-Since реально йде в заголовках, Last-Modified читається.
captured = {}


def fake_get(url, headers=None, params=None, timeout=None):
    captured['headers'] = dict(headers or {})
    return FakeResp(200, {'Last-Modified': LM}, PAYLOAD)


collector.requests = types.SimpleNamespace(get=fake_get)
res, total, lm, status = collector.fetch_auctions('tok', 'us', 1, {100}, set(),
                                                  if_modified_since=LM)
check('200 status', status, 200)
check('заголовок If-Modified-Since надіслано', captured['headers'].get('If-Modified-Since'), LM)
check('Last-Modified прочитано', lm, LM)
check('лотів зібрано', len(res[100]['lots']), 2)

# 3a. Тимчасова порожня відповідь Blizzard повторюється, а не валить цикл.
responses = [
    BadJsonResp(200),
    FakeResp(200, {'Last-Modified': LM}, PAYLOAD),
]
calls = []


def retry_get(*args, **kwargs):
    calls.append((args, kwargs))
    return responses.pop(0)


collector.requests = types.SimpleNamespace(get=retry_get)
collector.time.sleep = lambda _: None
r, data = collector.get_json('https://example.invalid', headers={}, timeout=1)
check('порожній JSON повторено', len(calls), 2)
check('після повтора є дані', data, PAYLOAD)
check('після повтора HTTP 200', r.status_code, 200)

# 4. Запис: timestamp = час події, fetched_at = час запису, і вони РІЗНІ.
event_ts = collector.http_date_to_utc(lm)
written = collector.save_results(1, 'us', 'TestRealm', res, 999, event_ts,
                                 fetched_at='2026-08-06 15:33:00')
check('рядків записано', written, 1)
conn = sqlite3.connect(tmp)
row = conn.execute('SELECT timestamp, fetched_at, d1, d2 FROM prices').fetchone()
check('timestamp = час події', row[0], '2026-08-06 14:00:00')
check('fetched_at = час запису', row[1], '2026-08-06 15:33:00')
check_true('час події ≠ час запису', row[0] != row[1])
check('драбина на місці', (row[2], row[3]), (500, 900))

# 5. fetch_state: зберігається і читається; COALESCE не стирає last_modified на 304.
collector.save_fetch_state([('us:1', LM, event_ts, 200)])
check('стан збережено', collector.load_fetch_state()['us:1'], (LM, event_ts))
collector.save_fetch_state([('us:1', None, None, 304)])
check('304 не стер last_modified', collector.load_fetch_state()['us:1'], (LM, event_ts))

# 6. Прогін фіксується навіть без жодного записаного рядка.
run_id = collector.start_run()
collector.finish_run(run_id, status='ok', realms_polled=175, realms_modified=0,
                     rows_written=0)
runs = conn.execute("SELECT status, realms_polled, rows_written FROM collector_runs "
                    "WHERE id=?", (run_id,)).fetchone()
check('порожній цикл усе одно зафіксовано', runs, ('ok', 175, 0))

# 6a. Невдалий цикл має бути закритий, а не лишитись назавжди "running".
failed_run_id = collector.start_run()
collector.finish_run(failed_run_id, status='failed')
failed_run = conn.execute(
    "SELECT status, finished_utc IS NOT NULL FROM collector_runs WHERE id=?",
    (failed_run_id,),
).fetchone()
check('невдалий цикл закритий', failed_run, ('failed', 1))

# 7. Головна пастка: застиглий last_modified має піднімати алерт,
#    хоча опитування «успішні» і прогони йдуть.
healthcheck.DB_PATH = tmp
conn.execute("DELETE FROM fetch_state")
for i in range(10):
    conn.execute(
        "INSERT INTO fetch_state (source, last_modified_http, last_modified_utc, "
        "last_fetch_utc, last_status) VALUES (?,?,?,datetime('now'),304)",
        (f'us:{i}', LM, '2000-01-01 00:00:00')
    )
conn.execute("INSERT OR REPLACE INTO realms (id, region, name) VALUES (1,'us','TestRealm')")
for _ in range(40):
    conn.execute("INSERT INTO collector_runs (started_utc, status) "
                 "VALUES (datetime('now'), 'ok')")
conn.commit()

failures, metrics = [], {}
healthcheck.check_continuity(failures, metrics)
codes = {code for code, _ in failures}   # Failure = (code, message)
check_true('застиглі дані спіймано', 'stale_last_modified' in codes, str(codes))
check_true('цикли пораховано з collector_runs', metrics.get('cycles_24h', 0) >= 40,
           str(metrics.get('cycles_24h')))

# 8. Дзеркальна перевірка: свіжий last_modified алерту не дає (гейт не завжди червоний).
conn.execute("UPDATE fetch_state SET last_modified_utc = datetime('now')")
conn.commit()
failures2, metrics2 = [], {}
healthcheck.check_continuity(failures2, metrics2)
codes2 = {code for code, _ in failures2}
check_true('свіжі дані алерту не дають', 'stale_last_modified' not in codes2, str(codes2))

# 9. Завислий журнал запуску має бути видимий одразу, не після 24 годин.
conn.execute(
    "INSERT INTO collector_runs (started_utc, status) "
    "VALUES (datetime('now', '-21 minutes'), 'running')"
)
conn.commit()
failures3, metrics3 = [], {}
healthcheck.check_continuity(failures3, metrics3)
codes3 = {code for code, _ in failures3}
check_true('завислий прогін спіймано', 'collector_run_stuck' in codes3, str(codes3))

conn.close()

if FAILS:
    print('FAIL')
    for f in FAILS:
        print(' -', f)
    sys.exit(1)
print('OK: усі негативні тести Етапу 2 пройдені')
