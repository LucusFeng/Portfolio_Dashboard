# Phase 3.0 Dev Note 1225 - Read-Only JSON API

Date: 2026-12-25

Implemented the [Phase 3.0 JSON API](phase3.0-json-api-foundation-spec.md) so future
charts and local AI agents can read the same portfolio figures as the dashboard.

## Endpoints

- `GET /api/dashboard` serializes the full `build_dashboard_data()` result with
  `dataclasses.asdict`. It includes account and consolidated holdings, cash, returns,
  batch PnL, contribution history, price checks, and reconciliation warnings.
- `GET /api/meta` returns the latest snapshot date, mixed-date and pending-PnL flags,
  refresh messages, and SQLite schema version. It shares the dashboard's freshness
  logic and skips consolidation and historical calculations.
- Each request reads one consistent SQLite snapshot through a read-only connection.
  Both routes return `Cache-Control: no-store`. The server runs on loopback without
  authentication for local clients.

## Reading the Numbers

- Each holding carries an `instrument_id` for joining account rows to consolidated
  listings. Weights are fractions, so `0.125` means 12.5%. Return fields use percentage
  points, so `12.5` means 12.5%.
- Portfolio values include CIBC. Headline TWR, Simple Return, and contributions cover
  IBKR. Check `has_mixed_snapshot_dates` alongside `as_of_date`, which reports the
  latest displayed account date.
- JSON preserves full numeric precision. Pending CAD PnL and unavailable cash
  conversions appear as `null`. A reported zero remains numeric.

## Local Check

With the dashboard running, open either URL in a browser or run these commands.

```bash
curl -fsS http://127.0.0.1:8000/api/meta | python -m json.tool
curl -fsS http://127.0.0.1:8000/api/dashboard | python -m json.tool
```

## Verification

The full suite passed 87 tests. HTTP tests compared the JSON field for field against
the service output and checked read-only access, mixed dates, missing FX, and pending
PnL. A local Uvicorn check verified both endpoints and the HTML dashboard against one
temporary database. The user also confirmed the API output locally.
