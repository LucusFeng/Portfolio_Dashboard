# Dev Spec — EOD Market Data Layer (Yahoo Finance), with T-1 Alignment

## Goal

Introduce a **standalone EOD market-data layer** — its own table, its own data model,
decoupled from any broker account. It serves two distinct jobs:

1. **CIBC valuation (consume):** derive CIBC positions' daily value/PnL from the market close,
   since CIBC is a seeded cost/quantity base with no live price feed.
2. **IBKR reconciliation (cross-check only):** IBKR still inherits value/PnL from Flex; the
   market-data close is compared against IBKR's own derived price as a data-quality check — it
   does NOT replace the Flex figures.

Source: **Yahoo Finance** (`yfinance`, already a dependency). Attributes: ticker, date, open,
high, low, close, adjusted close, volume.

**The critical design constraint — T-1 alignment.** The dashboard is effectively T-1 because
IBKR Flex reports the prior EOD. If CIBC were priced at *today's* close while IBKR shows T-1,
the consolidated view would mix two dates and produce confusing/incomparable numbers. So CIBC
consumes the market-data row **at the Flex snapshot's as-of date**, never "today."

---

## Design principle: market data is a PROVIDER, not a broker

The layer is deliberately account-agnostic. It is a `ticker × date → OHLCV` service that any
consumer can read. This is the robustness property that distinguishes it from the rejected
"borrow IBKR's price for CIBC" approach: nothing here depends on which account holds what, or
on IBKR ingestion having run. CIBC is priced off *the market*, not off a sibling broker's
account state.

---

## Part 1 — New table: `market_data_eod`

`app/repository/db.py` (bump `SCHEMA_VERSION` 12 → 13; dev DB resets on bump, expected):

```sql
-- Standalone EOD market data (Yahoo Finance). Account-agnostic; keyed by instrument + date.
CREATE TABLE IF NOT EXISTS market_data_eod (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    yahoo_ticker TEXT NOT NULL,        -- the exact symbol requested from Yahoo (e.g. 'AMD', 'SHOP.TO')
    date TEXT NOT NULL,                -- trading date, YYYY-MM-DD (EOD)
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    adjusted_close REAL,
    volume REAL,
    currency TEXT,                     -- quote currency Yahoo returns (USD/CAD)
    source TEXT NOT NULL DEFAULT 'yahoo',
    ingested_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (instrument_id, date)
);

CREATE INDEX IF NOT EXISTS idx_market_data_eod_lookup
ON market_data_eod(instrument_id, date);
```

Add to the `TABLES` drop list.

**Why a new table, not an extension of `prices`:** `prices` is a thin single-point
(instrument, as_of, price) store for the derived-value fallback. Market data is a richer,
first-class OHLCV series with adjusted close and volume — a different concern with its own
lifecycle (daily append, backfill, its own provider). Keeping it separate avoids overloading
`prices` and lets the market-data series stand on its own for future analytics (charts,
indicators, the Phase 3 analysis screens).

### Models
Add `ParsedMarketDataBar` (or `MarketDataBar`) to `app/models.py`: instrument_id-resolvable
fields (yahoo_ticker, date, open, high, low, close, adjusted_close, volume, currency).

---

## Part 2 — Yahoo ticker identity

Yahoo uses its own symbol convention: plain symbol for US listings (`AMD`), suffix for others
(`SHOP.TO` for TSX). The `instruments` table keys by `symbol` + `currency` + `country`.

- Add a resolver `yahoo_ticker_for(instrument)`:
  - US-listed (country US / currency USD, no suffix needed) → `symbol`.
  - TSX / Canadian (`.TO` already in symbol, or country CA) → ensure `.TO` suffix.
  - Store the resolved `yahoo_ticker` on each `market_data_eod` row so the fetcher is
    self-describing and mis-maps are visible in the data.
- Keep the join key as `instrument_id` (not the string) so market data joins cleanly to
  positions regardless of symbol convention.
- For the current CIBC holdings (AMD, GOOG, AMZN, CELH, QQQ, META, NVDA, SOFI — all US/USD),
  the Yahoo ticker == symbol. The `.TO` logic is forward-looking for when a Canadian name
  appears.

---

## Part 3 — Fetcher — `app/ingestion/market_data.py` (new)

- `fetch_eod(tickers: list[str], start: str, end: str) -> list[MarketDataBar]` using
  `yfinance`. Pull OHLCV + adjusted close + volume. `yfinance` returns `Adj Close` distinct
  from `Close` — capture both.
- **Which instruments to fetch:** the distinct set of instruments that need market data —
  minimally every instrument held in a CIBC position; optionally all held instruments (so IBKR
  reconciliation has data too). Make it a parameter: `fetch_for="cibc"` (default) vs `"all"`.
- **Date range — the lookback rule (LOCKED):** every pull fetches a range, never a single day.
  The range start is computed as **the earlier of**:
  1. a **minimum rolling window**: `alignment_date − 7 calendar days` (≈ a trading week — a
     calendar window, NOT "exactly 5 bars", so weekends/holidays can't leave the pull short),
     and
  2. a **gap-fill anchor**: `latest_market_date(conn) + 1 day` (the day after the newest row
     already stored).

  Formally: `start = min(alignment_date − 7d, latest_market_date + 1d)`; `end = alignment_date`
  (the Flex as-of date — see Part 5). On an **empty table** (no stored rows), `latest_market_date`
  is undefined → use the 7-day window alone (first pull seeds roughly a week).

  **Why both:** the 7-day window guarantees a healthy overlap for self-healing on every run;
  the gap-fill anchor guarantees **continuous history with no holes even if the dashboard sits
  unused for weeks** (the window alone would only reach back 7 days from each run, leaving a gap
  after a long idle period). Taking the earlier of the two means: normal daily use → a short
  ~7-day pull; after a long gap → a pull that reaches all the way back to the last stored row.
  Either way, no holes, and duplicates in the overlap are discarded by the upsert.
- **Progressive upsert (LOCKED):** every fetched bar is upserted on the `(instrument_id, date)`
  unique key — existing rows (same ticker, same date) are discarded/ignored, new rows kept.
  This is idempotent: re-running a pull changes nothing already present. Same pattern as the
  `daily_nav` backfill.
- **Retain ALL history (LOCKED):** never prune `market_data_eod`. The full OHLCV series
  accumulates indefinitely — it is the data foundation for the upcoming visualization / Phase 3
  work (per-holding price charts, cost-vs-market-over-time, time-series weights). Retention is
  nearly free now and painful to backfill later.
- **Network note:** `yfinance` calls Yahoo over HTTPS. In the local/home-server deployment
  this is fine; in a restricted sandbox the outbound call may be blocked — the fetcher should
  fail soft (record a failed run, don't crash ingestion).
- Robustness: Yahoo occasionally returns partial/NaN rows (holidays, halts). Drop NaN-close
  rows; log tickers that returned nothing.

### Repository — `app/repository/market_data.py` (new)
- `upsert_market_data(conn, bars)` → upsert on `(instrument_id, date)`.
- `get_eod(conn, instrument_id, date)` → one bar (exact date).
- `get_eod_asof(conn, instrument_id, date)` → the bar on `date`, or the most recent bar
  **on-or-before** `date` (handles weekends/holidays: if the Flex as-of date is a date Yahoo
  has no bar for, fall back to the latest prior trading day).
- `latest_market_date(conn)` → max `date` present (used as the gap-fill anchor in Part 3's
  lookback rule; returns None on an empty table).
- `compute_lookback_start(conn, alignment_date)` → implements the LOCKED rule:
  `min(alignment_date − 7 calendar days, latest_market_date + 1 day)`, or `alignment_date − 7d`
  when the table is empty. Keep this as a small, unit-tested pure function.

---

## Part 4 — CIBC valuation CONSUMES market data (the core use)

CIBC positions are seeded with cost/quantity but need a daily mark. Wire the CIBC value to the
market-data close:

- When building CIBC holdings for display, for each CIBC position:
  - `mark = get_eod_asof(conn, instrument_id, cibc_as_of_date).close`
  - `value_native = quantity × mark`
  - `value_base = value_native × fx` (USD→CAD; fx from the existing portfolio-wide rate / the
    seeded CIBC fx, consistent with the CIBC seeding spec)
  - `unrealized_pnl (USD) = value_native − cost_basis` (cost_basis seeded from the CSV)

  **PnL definition (LOCKED): total unrealized PnL** = market value − cost basis (the lifetime
  gain since purchase). This is exactly what the CIBC CSV's "Gain/loss $" column shows and what
  the dashboard already displays for IBKR positions — so CIBC and IBKR use the *same* PnL lens
  and consolidate consistently. **Day-over-day "daily change" PnL is explicitly NOT in scope
  here** — it's a deferred, cross-broker "second-day" item (it needs two dated bars per position
  and would be added for IBKR and CIBC together, not just CIBC). Do not compute it in this spec.
- **Where this lives:** two viable approaches —
  - **(Recommended) Refresh CIBC `position_values` from market data.** A service step
    recomputes CIBC rows' `value_native`/`value_base`/`mark_price` from the market-data close
    at the aligned date and upserts them (source stays `cibc_csv_holdings`, or a new
    `cibc_market_priced` to distinguish seeded-mark vs market-mark). Keeps the read path
    unchanged — CIBC still flows through the `position_values` branch of
    `latest_position_marks`.
  - Alternative: compute the CIBC mark at read time via a join. More complex join logic in an
    already-large query; prefer the refresh approach.
- **If no market-data bar exists** for a CIBC instrument at the aligned date → fall back to the
  seeded CSV `Closing price` (the snapshot's own mark) and flag the row as "seeded mark (no
  market data)". Never show a blank.

---

## Part 5 — T-1 ALIGNMENT (the timing rule)

This is the requirement that prevents a confusing dashboard. **CIBC must be priced at the IBKR
Flex snapshot's as-of date, not today's date.**

- **Determine the alignment date** = the latest IBKR `position_values.snapshot_date` (the Flex
  EOD date the dashboard is currently reflecting). Call it `flex_as_of`. This already exists in
  the data (it drives the "Data as of X market close" header).
- **CIBC consumes market data at `flex_as_of`**, via `get_eod_asof(instrument_id, flex_as_of)`.
  So if today is T and Flex reports T-1, CIBC is priced at T-1's close — matching IBKR.
- **The daily market-data pull should target `flex_as_of`**, not `today`. When the daily job
  runs, it fetches the EOD bar for the Flex as-of date (and any missing recent dates to
  backfill gaps). This keeps the market-data series synced to the same date the rest of the
  dashboard reflects.
- **Edge case — mixed snapshot dates:** the dashboard already handles accounts with different
  close dates (the mixed-date banner). CIBC aligns to the IBKR consolidated as-of date used for
  the headline; if IBKR accounts themselves disagree, use the same "latest complete" date the
  existing logic picks. Document that CIBC follows the dashboard's as-of, whatever that resolves
  to.
- **Result:** one coherent as-of date across IBKR (from Flex) and CIBC (market data at the Flex
  date). The header's "Data as of X" is true for every position, not just IBKR.

---

## Part 6 — IBKR RECONCILIATION (cross-check only, does not change valuation)

IBKR keeps inheriting value/PnL from Flex. Market data is a **data-quality check**:

- For each IBKR position, compare:
  - `ibkr_derived_price` = `COALESCE(mark_price, value_native/quantity)` (the figure in the
    screenshot — what we already compute in `latest_position_marks`).
  - `market_close` = `get_eod_asof(instrument_id, flex_as_of).close`.
  - `diff_pct = (ibkr_derived_price − market_close) / market_close`.
- Store or surface the comparison (a reconciliation view/section, or a per-row flag when
  `abs(diff_pct)` exceeds a tolerance, e.g. 0.5–1%). Small diffs are expected (IBKR mark vs
  Yahoo close can differ slightly — different snapshot instant, adjusted vs raw). Large diffs
  flag a data problem (wrong ticker mapping, stale Flex, corporate action).
- **This never overrides Flex.** It's a monitor. Keep it clearly separate from valuation so the
  "mirror IBKR" principle holds.
- Use **raw `close`** (not adjusted) for the IBKR price reconciliation, since IBKR's mark is a
  raw price. (Adjusted close matters for return series, not point-in-time mark comparison.)

---

## Part 7 — Ingestion wiring & the refresh sequence (expected behavior, LOCKED)

The "Refresh all" button drives a **strictly ordered, serial** sequence. The ordering is not
cosmetic: each step depends on an output of the previous one. Parallelizing would break the
alignment-date dependency.

### The sequence (maps to the user's expected behavior 1→4)

1. **User clicks "Refresh all"** on the UI (`POST /refresh/transactions`, the existing
   all-accounts path). Market-data refresh is folded into this same action.

2. **IBKR Flex pull runs FIRST.** Existing behavior — ingest all logins, write
   `position_values`, establish the snapshot. This produces `flex_as_of` (Part 5), which every
   later step keys off. (Also exposed as its own `POST /refresh/market-data` for manual/debug
   runs, which resolves `flex_as_of` from the latest stored IBKR snapshot.)

3. **Market-data pull runs SECOND**, now that `flex_as_of` is known:
   - `alignment_date = flex_as_of`.
   - `start = compute_lookback_start(conn, alignment_date)` — the LOCKED rule:
     `min(alignment_date − 7 calendar days, latest_market_date + 1 day)`; 7-day window alone on
     an empty table. So **the first pull seeds ~a week of history; every later pull extends
     progressively; and a pull after a long idle period backfills the whole gap** up to the
     last stored row.
   - `end = alignment_date`.
   - Fetch OHLCV for the needed tickers over `[start, end]`, **upsert** on `(instrument_id,
     date)` — duplicates (same ticker, same date) discarded, new rows kept. History retained
     indefinitely.
   - Record a run (`record_run(conn, "market_data", ...)`).

4. **CIBC reprice + consolidate runs THIRD:**
   - For each CIBC position, read the market bar at `flex_as_of` via
     `get_eod_asof(instrument_id, flex_as_of)` (weekend/holiday → most-recent-prior bar).
   - Recompute `value_native = qty × close`, `value_base = value_native × fx`,
     **total unrealized PnL = value_native − cost_basis** (the LOCKED definition), and upsert
     the CIBC `position_values` rows at `flex_as_of`.
   - CIBC now sits at the **same as-of date as IBKR**, so the consolidated view (Holdings,
     Accounts, grand total, the upcoming weight/pie visuals) is one coherent, date-aligned
     picture. No today-vs-T-1 mismatch.
   - IBKR reconciliation (Part 6) can run alongside this step since it reads the same bars.

### Fail-soft (LOCKED)

- A market-data fetch failure (Yahoo unreachable, ticker returns nothing) records a failed/
  partial run but **does not break IBKR ingestion** and **does not blank CIBC** — CIBC falls
  back to its seeded CSV `Closing price` and the row is flagged "seeded mark (no market data)".
- A partial pull (some tickers succeed, some fail) upserts what succeeded and logs the misses;
  the next refresh's overlap window re-attempts the gaps.

---

## Tests — `tests/`

- **Schema/repo:** upsert OHLCV bars; `get_eod_asof` returns exact-date bar, and falls back to
  most-recent-prior bar when the exact date is a non-trading day.
- **Yahoo ticker mapping:** US symbol → itself; a `.TO` name → `.TO` suffix; stored
  `yahoo_ticker` matches what was requested.
- **CIBC valuation from market data:** given a seeded CIBC AMD (qty 65, cost 10527.30) and a
  market bar close 424.39 at `flex_as_of` → value_native 27585.35, USD PnL ≈ 17058.05
  (reconciles to the CSV's own figures when the close matches the snapshot — a nice built-in
  check).
- **Lookback rule (LOCKED logic):** `compute_lookback_start` —
  - empty table → `start == alignment_date − 7d`;
  - recent data present (newest row within the window) → `start == alignment_date − 7d` (window
    wins, healthy overlap);
  - long gap (newest row is weeks before alignment) → `start == latest_market_date + 1d` (gap-
    fill wins, reaches back to the last stored row);
  - assert `end == alignment_date` in all cases.
- **Progressive load / no holes:** seed an empty table via one pull (≈ a week of bars); a second
  pull at a later alignment date extends the series with **no duplicate rows** (upsert dedup on
  ticker+date) and **no gap** between the two ranges.
- **T-1 alignment (critical):** with IBKR `flex_as_of = T-1` and "today" = T, CIBC consumes the
  T-1 market bar, NOT the T bar. Assert the date used equals `flex_as_of`.
- **Weekend/holiday fallback:** `flex_as_of` on a day with no Yahoo bar → uses most recent
  prior trading day; no blank.
- **IBKR reconciliation:** diff_pct computed from `COALESCE(mark_price, value/qty)` vs market
  close; within tolerance passes, a planted large gap flags. Confirm valuation is unchanged
  (Flex figures still drive IBKR value/PnL).
- **Fail-soft:** market-data fetch raising → failed run recorded; CIBC falls back to seeded
  mark; IBKR unaffected; dashboard still renders.

## Verification

- Run "Refresh all": IBKR ingests (as-of T-1) → market data pulls over the lookback range
  ending T-1 → CIBC reprices at the T-1 close. Header "Data as of T-1" is true for both brokers.
  CIBC's total unrealized PnL now reflects the current market (at the aligned date) rather than
  being frozen at the seed, and updates on each refresh as marks move. IBKR values unchanged; a
  reconciliation indicator shows IBKR-derived price vs market close with small expected diffs.
- Run it again a few days later: `market_data_eod` has grown (no gap, no dupes); CIBC and IBKR
  both advance to the new T-1 together.

## Notes / forward hooks

- The OHLCV series (with volume + adjusted close), retained indefinitely, is reusable by the
  upcoming visualization / Phase 3 analysis work (price charts, indicators, per-holding history,
  time-series weights) — this layer is an asset beyond CIBC pricing.
- **Deferred "second-day" item (both brokers):** day-over-day "daily change" PnL (today's value
  − prior trading day's value). Needs two dated bars per position; add it for IBKR and CIBC
  together as a new column once this layer's history is accumulating. Not in this spec.
- Adjusted close is stored but used only where total-return series are needed; point-in-time
  marks and reconciliation use raw close.
- FX for CIBC CAD value continues to use the portfolio-wide rate (consistent with cash + CIBC
  seeding specs); a future enhancement could pull a USDCAD EOD series into this same layer for
  fully date-aligned FX, but that's out of scope here.
