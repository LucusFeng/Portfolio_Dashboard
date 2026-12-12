# Dev Spec — CIBC Holdings Snapshot Seeding

## Goal

Seed the **static CIBC TFSA** into the dashboard from a **holdings-snapshot CSV** (not a
transaction log), so the consolidated view, Accounts section, and grand total reflect the
*entire* equity picture across brokers. This is a prerequisite for the visualization work —
pie charts and portfolio weights are wrong if ~CAD 93K of CIBC holdings is missing.

**Mental model: data seeding.** CIBC is static and nearly maxed out. No cash, no
contributions, no transactions, no TWR/NAV. Holdings + valuation only. Re-seed manually by
dropping a new CSV when marks or positions change (rare). A re-seed overwrites the prior CIBC
snapshot.

**Scope boundary (important):**
- CIBC appears in: **Consolidated Holdings, Account Drilldown, Accounts table, grand total,
  and the (upcoming) weight/pie visualizations.**
- CIBC does NOT appear in: **Contributions, TWR, Simple Return, daily NAV, growth chart, Batch
  PnL.** Those all require transaction/cash-flow data this file does not contain. CIBC is a
  holdings-and-valuation citizen, not a returns citizen.

Verified against the real file `AccountHoldings-BookValue.csv` (account `60664582 TFSA`, as of
November 20, 2026, 8 USD equity positions).

---

## The file format (verified)

The current `parse_cibc_transactions` **cannot read this file** — it expects dated
transaction rows and silently inserts zero. This is a different CIBC export: a position
snapshot. Structure:

```
Line 1:  "60664582 TFSA - Combined Holdings"      <- account external id + tax type
Line 2:  "LUTONG FENG"                             <- account holder (ignore)
Line 3:  "November 20, 2026 12:00 AM ET"           <- snapshot date
Line 4:  "As of previous market close"
Line 7:  "Exchange rate","1 USD = 1.43400 CAD"     <- FX rate (USD->CAD)
Line 10-12: per-currency summary block (CAD/USD rollup) — can validate against, skip storing
Line 15: header row: Asset type,Currency held in,Symbol,Market,Description,Quantity,
         Average Cost,Closing price,Closing value,Book value,Gain/loss $,Gain/loss %,% of portfolio
Line 16-23: the 8 position rows
Line 24+: trailing blank rows
```

### Per-position columns → data model mapping

| CSV column | Example (AMD) | Maps to `position_values` field |
|---|---|---|
| Symbol | `AMD` | instrument.symbol |
| Description | `ADVANCED MICRO DEVICES INC COM` | instrument.name |
| Currency held in | `USD` | `native_currency` |
| Quantity | `65` | `quantity` |
| Average Cost | `161.9585` | `cost_basis_price` |
| Closing price | `424.39` | `mark_price` |
| Closing value | `27,585.35` | `value_native` (USD) |
| Book value | `10,527.30` | (cost basis = Avg Cost × Qty; = Book value) |
| Gain/loss $ | `17,058.05` | USD unrealized PnL (derived field, see below) |
| Asset type | `Equities` | instrument.asset_class = `EQUITY` |

Derived:
- `value_base` (CAD) = `value_native × 1.434` (FX from line 7).
- `fx_rate_to_base` = `1.434` (from line 7).
- `fifo_pnl_unrealized` (CAD PnL) = **not natively available**. See CAD PnL decision below.

**Validation hook:** the per-currency summary block (line 12: USD closing value `65,137.31`,
book `47,015.28`, gain `18,122.03`) should equal the sum of the parsed position rows. Assert
this in the parser/test as a self-check that no rows were dropped.

---

## Why this fits the data model cleanly (no schema change to `position_values`)

The dashboard read (`latest_position_marks` in `app/repository/portfolio.py`) is a UNION:
- **Branch 1 (`value_source='IBKR Flex'`)** reads `position_values`: mark_price, value_native,
  value_base, cost_basis_price directly.
- **Branch 2 (`value_source='Price'`)** reads `positions` + `prices` + `lots` (the derived
  fallback).

CIBC's snapshot is a **finished `position_values` row** — it carries its own mark, native
value, base value, and cost basis. So CIBC seeds into **Branch 1's table**, reusing the rich
path, with **no dependency on `lots` or the `prices` table**. This is a better fit than the
old "derived" plan (quantity × gateway price × FX), which we can now abandon for CIBC.

One cosmetic issue: Branch 1 hardcodes the literal `'IBKR Flex'` as `value_source`. It should
become per-row so the UI can distinguish brokers (see Change 5).

---

## Changes by layer

### 1. New parser — `app/ingestion/cibc_csv.py`

Add `parse_cibc_holdings(csv_text) -> ParsedCibcHoldings` (new; keep the existing
`parse_cibc_transactions` untouched for now — see Note). Returns:
- `account_external_id`: parsed from line 1 (`"60664582"` — take the leading token before
  `TFSA`).
- `tax_type`: `"TFSA"` (from line 1).
- `snapshot_date`: parse line 3 (`November 20, 2026` → `2026-11-20`).
- `fx_rate_to_base`: parse line 7 (`1 USD = 1.43400 CAD` → `1.434`).
- `positions`: list of parsed rows, each → a `ParsedPositionValue`-shaped record.

Parsing approach: the file has a ragged preamble, so **don't use a plain header-row
DictReader from row 0**. Instead:
- Read all rows with `csv.reader`.
- Scan for the line starting with `Exchange rate` → grab FX (regex `([\d.]+)\s*CAD`).
- Scan for the header line starting with `Asset type` → positions are the contiguous
  non-blank rows after it until the first blank row.
- For each position row, map columns by the header names (robust to column reordering).
- Strip `$` / `,` from numerics (reuse the existing `_float` helper).
- Guard: skip rows with empty Symbol or zero Quantity.

Add a `ParsedCibcHoldings` dataclass and a `ParsedPositionValue`-compatible row to
`app/models.py` (or reuse `ParsedPositionValue` directly if its fields line up — it already
has symbol, name, quantity, value_native, value_base, native_currency, fx_rate_to_base,
mark_price, cost_basis_price, fifo_pnl_unrealized).

### 2. Make `upsert_position_values` broker-aware — `app/repository/position_values.py`

Currently line ~19 hardcodes:
```python
account_id = upsert_account(conn, "IBKR", value.account_external_id, value.account_label)
```
and the alias uses `"IBKR"`. Parameterize the broker so CIBC rows register under broker
`"CIBC"`:
- Add a `broker: str = "IBKR"` parameter to `upsert_position_values`.
- Use it in both the `upsert_account(conn, broker, ...)` and `upsert_alias(conn, broker, ...)`
  calls.
- Pass `tax_type` through to `upsert_account` (so CIBC gets `tax_type="TFSA"`; IBKR path keeps
  its default). Simplest: add `tax_type` to `ParsedPositionValue` or pass a parallel arg.

This is the only change needed to the writer — the INSERT/upsert SQL already covers every
field CIBC provides. The `ON CONFLICT (snapshot_date, account_id, instrument_id)` upsert means
**re-seeding the same CIBC file overwrites cleanly** (the manual re-seed workflow).

### 3. New route — `app/routes/dashboard.py`

Add `POST /upload/cibc-holdings` (distinct from the existing `/upload/cibc` transaction
endpoint; keep that one):
```python
@router.post("/upload/cibc-holdings")
async def upload_cibc_holdings(file: UploadFile = File(...), conn=Depends(db_conn)):
    try:
        content = (await file.read()).decode("utf-8-sig")
        parsed = parse_cibc_holdings(content)
        with transaction(conn):
            n = upsert_position_values(
                conn,
                parsed.positions,
                snapshot_date=parsed.snapshot_date,
                source="cibc_csv_holdings",
                broker="CIBC",
                ingested_at=now_iso(),
            )
            record_run(conn, "cibc_holdings", "success",
                       f"Seeded {n} CIBC holdings as of {parsed.snapshot_date}.")
    except Exception as exc:
        with transaction(conn):
            record_run(conn, "cibc_holdings", "failed", str(exc))
    return RedirectResponse("/", status_code=303)
```
Note: CIBC seeding does **not** call `rebuild_derived_state` — there are no transactions to
derive from. It writes `position_values` directly. (This is the key structural difference from
every other ingestion path.)

### 4. UI — `templates/dashboard.html`

- Relabel the existing CIBC upload control (or add a second one) to **"Upload CIBC Holdings
  CSV"** posting to `/upload/cibc-holdings`. If you want to keep only one CIBC button, point it
  at the holdings endpoint — the transaction endpoint is effectively unused for this static
  account.
- No other template change strictly required: CIBC rows flow through the existing Holdings /
  Consolidated / Accounts rendering automatically once they're in `position_values`.

### 5. Per-row value source label — `app/repository/portfolio.py` + `app/services/portfolio.py`

Branch 1 of `latest_position_marks` hardcodes `'IBKR Flex' AS value_source`. Change it to
derive from the row's `source` column so CIBC shows as its own broker:
```sql
CASE WHEN pv.source = 'cibc_csv_holdings' THEN 'CIBC' ELSE 'IBKR Flex' END AS value_source
```
This makes the Holdings table's source column honest (IBKR Flex vs CIBC) and lets the
visualizations optionally group/color by broker later.

---

## CAD PnL decision (the one asymmetry)

CIBC gives USD gain/loss only (`Gain/loss $`), not an FX-attributed CAD PnL like IBKR's
`fifoPnlUnrealized`. Options:

- **(Recommended) Leave `fifo_pnl_unrealized` NULL for CIBC.** The UI already handles "CAD PnL
  pending/absent" (the `cad_pnl_status` / banner machinery). CIBC's USD PnL still populates
  fully. Cleanest and most honest — we don't fabricate an FX-split we don't have.
- Alternative: set `fifo_pnl_unrealized = Gain/loss $ × 1.434` (a plain FX conversion of the
  USD gain). This fills the column but is *not* the same quantity as IBKR's FX-inclusive PnL
  (it ignores cost-basis FX drift). If chosen, label/caveat it so it's not mistaken for the
  IBKR-style figure.

Recommend NULL. CIBC is a holdings snapshot; USD PnL is the honest number it carries.

---

## What CIBC deliberately does NOT touch

- **Contributions / Simple Return:** need DEPOSIT transactions — not in this file. CIBC is
  excluded; the contribution tracker stays IBKR-only. (Fine — account is maxed, static.)
- **TWR / daily NAV / growth chart:** need a dated NAV series — not in this file. CIBC
  excluded.
- **Batch PnL / lots:** need trade history — not in this file. CIBC positions show at position
  level only; the Batch PnL section simply has no CIBC rows.
- **Grand total nuance:** CIBC's `value_base` (CAD) **is** included in `positions_total_cad`
  and the grand total — that's the whole point. But the return %s in the stat cards (TWR,
  Simple Return) remain IBKR-scoped. Worth a one-line note in the UI if the totals-vs-returns
  scope mismatch is confusing (e.g. "Returns reflect IBKR accounts only").

---

## Tests — `tests/`

- **Parse:** `parse_cibc_holdings` on the real file → 8 positions; account_external_id
  `60664582`; snapshot_date `2026-11-20`; fx `1.434`.
- **Self-check:** sum of parsed `value_native` == USD summary row (`65137.31`, ±0.01); sum of
  book values == `47015.28`.
- **Field mapping (AMD):** quantity 65, cost_basis_price 161.9585, mark_price 424.39,
  value_native 27585.35, value_base ≈ 39557.4 (27585.35 × 1.434).
- **Seeding:** `upsert_position_values(..., broker="CIBC", source="cibc_csv_holdings")` creates
  a CIBC account (broker CIBC, external_id 60664582, tax_type TFSA) and 8 position_values rows;
  no `lots`/`transactions`/`prices` rows created.
- **Re-seed idempotency:** ingest same file twice → still 8 rows (upsert on
  snapshot_date+account+instrument), values unchanged.
- **Read/label:** `latest_position_marks` returns CIBC rows with `value_source='CIBC'`; IBKR
  rows still `'IBKR Flex'`.
- **Consolidation:** SOFI and META (held in BOTH IBKR and CIBC) appear as separate per-account
  rows in Holdings and **combine** in the Consolidated view. (Confirm this is intended — see
  below.)
- **Grand total:** `positions_total_cad` increases by CIBC's summed `value_base` (~CAD 93,407).
- Existing suite still green (all changes additive; the one edit to `upsert_position_values`
  has a default `broker="IBKR"` so existing callers are unaffected).

## Verification

- Drop `AccountHoldings-BookValue.csv` via the new upload control → Accounts shows a CIBC TFSA
  row (~CAD 93K); Consolidated Holdings includes AMD/GOOG/AMZN/CELH/QQQ/META/NVDA/SOFI; grand
  total rises by the CIBC CAD value; SOFI/META show combined across IBKR+CIBC in consolidated.
- Returns cards (TWR/Simple) unchanged (IBKR-scoped). No Batch PnL rows for CIBC. No
  contribution rows for CIBC.

---

## One open question for you (affects the consolidation test)

**SOFI and META are held in both IBKR and CIBC.** Once CIBC is seeded, the Consolidated view
will show the *combined* position (e.g. SOFI = IBKR 283 + CIBC 283 = 566). That's the designed
behavior of a cross-broker consolidation platform — but confirm you want them merged in the
consolidated view (vs. kept broker-separate). The per-account Drilldown keeps them separate
regardless; this only affects the Consolidated roll-up.

## Note on the existing transaction parser

`parse_cibc_transactions` + `/upload/cibc` stay in place (untouched) but are effectively
dormant for this static account. If you never use the CIBC transaction export, they can be
removed in a later cleanup — not part of this spec. Flagged so the two CIBC paths aren't
confused.
