# WoW Auction House Tracker

Price intelligence across **175 game-economy markets** (92 EU + 83 US realms). Collects
auction prices through the official Blizzard API and answers one question:
**"which items are worth crafting today, and where?"**

Running unattended on a small ARM VPS since 5 June 2026.

## Measured, not estimated

Figures below were read from the live database on 30 November 2026; the queries that
produced them are in [Verifying these numbers](#verifying-these-numbers).

| | |
|---|---|
| Collection period | 2026-06-05 → 2026-11-30 (178 days) |
| Rows stored | **~27.8 million** — 20.24M realm prices · 7.34M commodity depth · 0.23M commodity prices |
| Database | 5.6 GB SQLite (WAL) |
| Realms covered | 175 of 175 connected realms, both regions |
| Collector runs (run log since 2026-08-06) | 6,496 — **6,476 ok, 8 degraded, 12 failed (99.7% clean)**; an ok run on every one of the 117 days |
| Realm polls | 1,134,700, of which 29 failed (**0.003%**) |

Three months ago (7 September) the same table read 9.6M rows, 1.79 GB and 1,773 runs; the
failure rate went down while the volume tripled.

The failure numbers are the point of that table. A collector sweeping 175 realms twice an
hour for months will meet expired tokens, 5xx responses and unreachable realms; the
design question is whether one bad realm aborts the sweep. It does not — a failed realm is
recorded in `collector_runs.realms_failed` and the sweep continues, which is why 29
failures across 1.1M polls cost no collection days.

## What changed since September

- **One alert policy** (`alert_policy.py` + `alert_policy.json`). Before, every script called
  Telegram directly, so the quiet-hours rule only covered the bot's reminders while price
  alerts arrived at 3 a.m. Now every channel goes through one gate, and a muted alert is
  dropped *before* alert state changes — otherwise a signal that fired at night would be
  spent on a message nobody saw and would not fire again in the morning. Infrastructure
  alerts (collector down, stale data) deliberately ignore quiet hours.
- **Market alerts are switched off, collection is not.** Price/restock alerts were turned
  off by choice in October; collection, analytics and infrastructure alerts keep running.
  This is a policy flag, not deleted code.
- **Health check** (`healthcheck.py`) now also verifies the off-host backup: archive
  present, checksum valid, age under 72 h — a backup that silently stopped is an alert.
- **Procurement logic** split into testable modules: `price_ladder.py` (order-book depth),
  `cost_basis.py` (reagent cost from actual purchases, with snapshots), `availability.py`,
  `procurement_alerts.py` (percentile p10 with 3% tolerance, not distance from the minimum),
  `restock_alerts.py`.
- **Tests:** nine self-checking scripts (`test_*.py`, `python test_x.py` → `OK` or a list of
  failures), including negative tests that feed broken input on purpose.

## What it does

- Sweeps every connected realm twice an hour, with a full run every three hours
- Tracks profession tools, decor items and their reagents
- Computes per-item profit margins: reagent cost against sale price, per realm
- Stores order-book **depth** — `d1/d2/d3/d5/d10`, the price of the Nth cheapest *unit*,
  i.e. the marginal price at depth N — not just the lowest ask, so a single cheap auction
  cannot masquerade as supply
- React dashboard with region tabs, sortable columns and expandable per-realm rows
- Telegram alerts for procurement opportunities, ranked by percentile rather than by
  distance from the minimum — an outlier is not the same thing as an opportunity
  (currently off by policy, see above)

## Schedule

| Cadence | Job |
|---|---|
| `:15`, `:45` | collect-only sweep |
| every 3h | full sweep with recomputation |
| every 30 min | health check |
| hourly at `:55` | procurement alerts |
| daily 01:30 | local database backup |
| daily 18:30 | off-host backup |

## Architecture

```
run_collector.py (cron) ──> Blizzard API (OAuth client-credentials)
        │                     realms / auctions / commodities
        └──> SQLite ──> prices · commodity_prices · commodity_depth
                        realms · collector_runs (one row per sweep)
                 │
app.py (Flask) ──> REST API (/api/realms, /api/min_prices, …)
                 └──> static/ React dashboard
procurement_alerts.py ──> Telegram
healthcheck.py ──> writes .health_state.json, alerts on staleness
```

Every sweep writes a row to `collector_runs`: realms polled, realms modified, realms
failed, rows written. A run that dies halfway leaves a row saying so, so a partial
collection cannot be mistaken for a complete one — the reliability figures above are read
straight out of that table rather than asserted.

The collector survives token expiry mid-run (re-authenticates and retries) and skips
unreachable realms without aborting the sweep.

## Setup

```bash
pip install -r requirements.txt   # flask, requests, python-dotenv
cp .env.example .env              # add your Blizzard + Telegram credentials
python run_collector.py           # one collection sweep (schedule via cron)
python app.py                     # dashboard on :5900
```

Get Blizzard API credentials at [develop.battle.net](https://develop.battle.net/). Item
lists live in `items.json` / `decor_items.json`; helper scripts (`fetch_items.py`,
`fetch_decor_recipes.py`, …) rebuild them from the game API.

## Verifying these numbers

```sql
-- rows and coverage (max(rowid) is used on the 5.6 GB file: a full COUNT(*) is a long
-- read on a database the collector writes to every 30 minutes; rows are never deleted)
SELECT MAX(rowid) FROM prices;                    -- 20239483
SELECT MIN(timestamp), MAX(timestamp),
       COUNT(DISTINCT realm_id), COUNT(DISTINCT item_id) FROM prices;

-- reliability, straight from the run log
SELECT status, COUNT(*) FROM collector_runs GROUP BY status;
SELECT SUM(realms_failed), SUM(realms_polled) FROM collector_runs;
SELECT COUNT(DISTINCT date(started_utc)) FROM collector_runs WHERE status = 'ok';
```

## Limits worth knowing

- Order-book depth starts 2026-08-06, not at the beginning of collection — anything
  earlier has the lowest ask only.
- Margins are computed from auction prices alone: they do not model the auction-house
  cut, crafting procs, or the price impact of your own buying.
- This repository is a published snapshot of a system that runs from a working directory
  on the host, so the commit history here is shorter than the system's own history.

## Stack

Python · Flask · React · Blizzard API (OAuth) · SQLite · Telegram Bot API
