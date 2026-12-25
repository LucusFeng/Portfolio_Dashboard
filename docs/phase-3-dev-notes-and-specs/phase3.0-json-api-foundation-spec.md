# Dev Spec — Phase 3.0: JSON API Foundation

## Scope

**This spec covers ONE thing: the read-only JSON API layer** that exposes Phase 2's
already-computed service-layer facts. It is the foundation every Phase 3.x feature (each graph,
each write feature, the insight agent) depends on. No feature logic, no charts, no new tables
here — those are separate 3.x specs. This spec ends when the API faithfully serves what
`build_dashboard_data()` already produces.

**Why this is its own phase:** every later piece reads this API. If the serialization contract is
wrong (loses a field, coerces `null`→0, re-derives a number), every downstream graph inherits the
bug. Get this layer exactly right, once, and the rest build on solid ground.

---

## Architectural principle (locked, carried from the Phase 3 decision)

The front end and any AI agent read **computed facts via this API**, never raw SQLite. The
service layer (`build_dashboard_data`) stays the single source of truth. This API is a thin
serialization wrapper — it computes nothing new, it re-derives nothing. Its only job is to turn
the existing dataclasses into JSON, faithfully.

- **One source of truth:** numbers in the JSON == numbers the dashboard renders == numbers that
  mirror IBKR. By construction, because both come from the same `build_dashboard_data` call.
- **Read-only** (except the explicit write endpoints introduced in later 3.x write specs — not
  here).
- **Local-first (Option B):** the API is served locally and bound to localhost. Data never leaves
  the machine. Both the browser front end and a local agent call the same `localhost` surface.

---

## Deployment / network posture (Option B — locked)

1. **Bind to localhost.** Run uvicorn on `127.0.0.1:8000`, NOT `0.0.0.0`. The API is reachable
   only from the user's own machine (browser tab, local agent, a future local MCP wrapper).
   Document the run command, e.g. `uvicorn app.main:app --host 127.0.0.1 --port 8000`.
2. **No auth.** Localhost-only + single-user means anything that can reach the API is already the
   user. Do not add tokens/login. Keep reads GET-only.
3. **CORS — same-origin preferred.** Decide how the front end is served:
   - **(Recommended) Same origin:** serve the front end as static files from this same FastAPI
     app → no CORS needed, simplest, nothing to misconfigure.
   - If a separate local dev-server origin is used (e.g. a bundler on `:5173`), add CORS
     middleware allowing **localhost origins only** (`http://localhost:*`, `http://127.0.0.1:*`).
     Never allow `*` — keep it localhost-scoped.
   - Default to same-origin unless the front-end build genuinely needs a separate port.

---

## Part 1 — New API router

`app/routes/api.py` (new), mounted in `app/main.py` alongside the existing dashboard router:
```python
# app/main.py
from app.routes.api import router as api_router
app.include_router(api_router)   # add next to the existing include_router(dashboard_router)
```
Router prefix: `/api`. All endpoints in this spec are GET and read-only.

The existing server-rendered `templates/dashboard.html` at `/` **stays untouched.** This API is
purely additive — it does not replace or modify the current page. (Front-end replacement, if any,
is a later decision; nothing here breaks the working dashboard.)

---

## Part 2 — The core endpoint: `GET /api/dashboard`

Serializes the full `DashboardData` from `build_dashboard_data(conn)`. This is THE endpoint — it
carries everything the mock and the first graphs need.

### The serialization contract (serve every field; do not drop or rename silently)

Build the JSON from the real dataclasses. Current field inventory (verified against the repo —
if the dataclasses gain fields later, the serializer should carry them):

**Top-level (`DashboardData` / `PortfolioData`):**
- `grand_total_cad`, `positions_total_cad`, `total_cad`
- `contributions_total_cad` (nullable), `simple_return_pct` (nullable),
  `time_weighted_return_pct` (nullable)
- `latest_fx_rate` (nullable), `as_of_date` (nullable)
- `has_mixed_snapshot_dates` (bool), `has_pending_cad_pnl` (bool)
- `last_ingestion_message` (nullable), `market_data_message` (nullable)
- `holdings` [], `consolidated` [], `account_summaries` [], `cash` {}, `price_checks` [],
  `batch_pnl` [], `contribution_wealth_points` [], `reconciliation_warnings` []

**Per holding (`HoldingRow`) — the key objects for the weight/return graphs:**
- `instrument_id` (int — **the stable join key** for later role/target features; must be present),
  `account_id` (nullable), `account_broker` (nullable), `account_label`
- `symbol`, `name`, `asset_class`, `currency`
- `quantity`, `derived_quantity` (nullable)
- `avg_cost` (nullable), `cost_basis` (nullable), `cost_basis_cad` (nullable)
- `price` (nullable), `market_value` (nullable), `market_value_cad` (nullable)
- `unrealized_pnl` (nullable), `unrealized_pnl_cad` (nullable)
- `pct_return_usd` (nullable), `weight_by_value` (nullable), `weight_by_cost` (nullable)
- `value_source`, `price_source` (nullable), `stale_reason` (nullable)
- `cad_pnl_status` (nullable), `pnl_message` (nullable)
- `snapshot_date`, `statement_generated_at`, `ingested_at`, `market_bar_date`,
  `market_fx_source`, `listing_exchange` (all nullable)

**Per account (`AccountSummary`):**
- `account_id`, `account_broker`, `account_label`, `market_value_cad`, `missing_prices`
- `twr_pct` (nullable), `cash_value_cad` (nullable), `total_value_cad` (nullable),
  `contributions_total_cad` (nullable), `simple_return_pct` (nullable)
- `snapshot_date`, `statement_generated_at`, `ingested_at` (nullable), `cad_pnl_pending` (int)
- `has_cibc_seed_marks` (bool), `mixed_mark_dates` (bool)

**Cash (`CashData` / `CashAccountRow`):**
- `cash_total_cad`, `contributions_total_cad` (nullable), `has_missing_fx` (bool)
- `accounts` []: `account_id`, `account_label`, `cad_cash`, `usd_cash`, `net_cash_cad`
  (nullable), `contributions_total_cad` (nullable), `status`

### Serialization rules (these are the correctness guarantees)

1. **`null` stays `null`.** Nullable fields (pending CAD PnL, missing FX, unpriced holdings) must
   serialize to JSON `null`, **never coerced to 0 or ""**. The front end must be able to
   distinguish "pending / unknown" from "zero" — this is the difference between an honest "—" and
   a wrong "$0.00". This is the single most important serialization rule.
2. **No re-computation.** The serializer reads dataclass fields as-is. It does not recompute
   weights, returns, totals, or FX. If a number isn't already on the dataclass, it is not
   invented here (it belongs in the service layer).
3. **Floats pass through at full precision.** Do not round in the API — rounding is a display
   concern for the front end. Serve the raw float; the chart formats it.
4. **Booleans and flags carried through** (`has_pending_cad_pnl`, `has_mixed_snapshot_dates`,
   `has_missing_fx`, `has_cibc_seed_marks`, `mixed_mark_dates`) so the front end can render the
   same banners/caveats the current dashboard shows.

### Units and Coverage

- `weight_by_value` and `weight_by_cost` are fractions. Fields with `pct` in the name use
  percentage points, where `12.5` represents a return of 12.5%. Monetary fields ending
  in `_cad` use CAD. Holding prices and native values use the holding's `currency`.
- The headline TWR, Simple Return, and contributions cover IBKR. Holdings and market
  value totals include CIBC. `grand_total_cad` and `positions_total_cad` cover positions,
  and `total_cad` includes the available cash. Check the missing-data flags and holding
  or account statuses when interpreting totals.
- `as_of_date` is the latest date across the displayed account snapshots. Read it
  alongside `has_mixed_snapshot_dates` and the account and holding dates.
- `contribution_wealth_points` is an IBKR wealth reference sampled at contribution events.

### Implementation approach

- Serialize the complete service dataclass and its nested dataclasses with
  `dataclasses.asdict`. Test response parity against the service output.
- Open a read-only SQLite connection and hold one read transaction per request.
  Database initialization stays in app startup. API responses use
  `Cache-Control: no-store` and accept localhost hostnames.

---

## Part 3 — Health / metadata endpoint

`GET /api/meta` is a small endpoint for the front end to show
freshness without pulling the full dashboard:
- `as_of_date`, `has_mixed_snapshot_dates`, `has_pending_cad_pnl`
- `last_ingestion_message`, `market_data_message`
- `schema_version` comes from SQLite's `user_version` and identifies the database schema.
  Refreshes can change portfolio data while this version stays constant.

Both JSON routes share the dashboard's freshness logic. The metadata route skips consolidated
holdings, batch PnL, historical contributions, and price checks. The existing `/health` route
continues to report operational status.

---

## What this spec does NOT include (deliberately — later 3.x files)

- No chart/graph rendering (each graph is its own 3.x spec with its own detailed requirements).
- No new DB tables (roles, targets, goals come with their write specs).
- No write endpoints (POST/PUT) — this is the read foundation only.
- No `/api/balance-trend`, `/api/roles`, `/api/targets`, `/api/goals` — those ship with their
  feature specs. (They'll mount on this same `/api` router.)
- No front-end code. This spec delivers the data surface; the UI is built against it separately.

The one forward-looking requirement: **`instrument_id` must be present on every holding** in
`/api/dashboard`, because the later role/target/goal features join on it. Everything else can
grow; that key must be there from 3.0.

---

## Tests — `tests/`

- **Faithful serialization:** `/api/dashboard` JSON reproduces `build_dashboard_data(conn)`
  field-for-field. Assert a known holding's `weight_by_value`, `pct_return_usd`,
  `market_value_cad` match the service-layer object exactly (no rounding, no re-derivation).
- **`null` preservation (critical):** a holding with pending CAD PnL serializes
  `unrealized_pnl_cad: null` (not 0); `has_pending_cad_pnl: true` present. A no-FX cash case
  serializes `net_cash_cad: null`, `has_missing_fx: true`.
- **`instrument_id` present** on every holding (the forward-looking join-key guarantee).
- **Full-precision floats:** a float field is not rounded in the response.
- **Nested shapes:** `cash.accounts[]`, `account_summaries[]`, `holdings[]`,
  `contribution_wealth_points[]` all serialize with their documented fields.
- **`/api/meta`:** returns `as_of_date` and the flags; `schema_version` matches the DB
  `user_version`.
- **Read-only / localhost:** the router exposes only GET; (CORS test if a separate origin is
  configured — allowed localhost origin passes, a non-localhost origin is not allowed).
- Existing suite green (purely additive; `templates/dashboard.html` and all existing routes
  unchanged).

## Verification

- Run locally: `uvicorn app.main:app --host 127.0.0.1 --port 8000`.
- `curl http://127.0.0.1:8000/api/dashboard` returns JSON whose numbers match the rendered
  dashboard at `/` for the same DB state — same totals, same weights, same returns.
- `curl http://127.0.0.1:8000/api/meta` returns the freshness/flags payload.
- Pending-PnL or missing-FX day: the JSON shows `null` (not 0) and the matching flag `true`.
- The existing HTML dashboard at `/` still renders unchanged.

---

## Note for the next 3.x specs

Each subsequent Phase 3 feature mounts on this `/api` router and reads this contract. The
build order from here:
- **3.1+** — the graphs (balance trend, weight bars/pies, return-vs-cost, concentration …), each
  its own spec where you detail the specific chart's requirements and intent.
- **3.x (write)** — roles, target weights, goals: new tables + write endpoints on this router.
- The insight agent reads `/api/dashboard` over localhost — same surface, no extra work.

This 3.0 foundation is what makes all of that a matter of reading one trustworthy endpoint.
