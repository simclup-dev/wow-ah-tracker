# WoW Auction House Tracker

Price intelligence across **175 game-economy markets** (92 EU + 83 US realms). Collects
auction prices through the official Blizzard API and answers one question:
**"which items are worth crafting today, and where?"**

Running unattended on a small ARM VPS since 5 June 2026.

## Measured, not estimated

Figures below were read from the live database on 7 September 2026; the queries that
produced them are in [Verifying these numbers](#verifying-these-numbers).

| | |
|---|---|
| Collection period | 2026-06-05 → 2026-09-07 (94 days, uninterrupted) |
| Rows stored | **9,604,873** — 7,264,550 realm prices · 2,241,581 commodity depth · 98,742 commodity prices |
| Database | 1.79 GB SQLite (WAL) |
| Realms covered | 175 of 175 connected realms, both regions |
| Items tracked | 211 realm items · 203 commodities · 28 with full order-book depth |
| Collector runs | 1,773 — **1,761 ok, 2 degraded, 10 failed (99.3% clean)** |
| Realm polls | 308,525, of which 21 failed (**0.007%**) |

The failure numbers are the point of that table. A collector sweeping 175 realms twice an
hour for three months will meet expired tokens, 5xx responses and unreachable realms; the
design question is whether one bad realm aborts the sweep. It does not — a failed realm is
recorded in `collector_runs.realms_failed` and the sweep continues, which is why 21
failures across 308,525 polls cost no collection days.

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
-- rows and coverage
SELECT COUNT(*) FROM prices;                      -- 7264550
SELECT MIN(timestamp), MAX(timestamp),
       COUNT(DISTINCT realm_id), COUNT(DISTINCT item_id) FROM prices;

-- reliability, straight from the run log
SELECT status, COUNT(*) FROM collector_runs GROUP BY status;
SELECT SUM(realms_failed), SUM(realms_polled) FROM collector_runs;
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
