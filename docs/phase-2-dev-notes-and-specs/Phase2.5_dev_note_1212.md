# Phase 2.5 Dev Note 1212 - CIBC Holdings Seeding

Date: 2026-12-12

Implemented [Phase 2.5](phase2.5_cibc-holdings-seeding-spec.md) to include the
CIBC TFSA in current holdings, CAD portfolio totals, and allocation weights.

## Import and Valuation

- **Upload CIBC Holdings CSV** accepts the Combined Holdings export and validates
  closing values and book values against its currency subtotals. Each accepted upload
  replaces the account's seeded holdings in one transaction. Removed tickers disappear,
  and older or invalid uploads preserve the current snapshot.
- The seed stores the CSV's quantity, exact book value, closing price, closing value,
  and USD/CAD rate. Schema v13 adds `book_value_native` to `position_values` through
  a preserving migration. The account row labels the export date as the CSV report
  date, since the file says "As of previous market close" and supplies no separate
  close date.
- CIBC unrealized PnL is closing value minus book value in the holding's native
  currency. CAD PnL is unavailable for the seed. The all-account totals include CIBC,
  while contributions, TWR, and Simple Return use IBKR data. The seed creates no
  transactions, lots, cash balances, or NAV history.

## Dashboard Follow-up

- The Holdings card counts consolidated listings. Shared listings merge in
  Consolidated Holdings and stay separate in Account Drilldown.
- For an IBKR-held listing, the consolidated Price column uses the latest available
  Flex mark, with Flex native position value divided by quantity as the fallback.
  CIBC-only listings use their CSV marks. Consolidated market value sums the account
  valuations at their respective marks, with mixed dates flagged on the dashboard.

## Verification and Phase 2.6 Handoff

Verified all eight holdings from the actual export in a temporary SQLite database.
The closing and book values matched the export subtotals, and a deliberately
incorrect subtotal was rejected. The full regression suite passed 72 tests.

Use another CSV when CIBC quantities or book values change. In
[Phase 2.6](phase2.6_eod-market-data-layer-spec.md), automatic CIBC repricing will wait
until the configured Flex logins agree on a market-close date. During mixed-date runs,
CIBC keeps its last usable valuation. The market-data layer will supply CIBC closing
prices and cross-check IBKR marks, with Flex authoritative for IBKR prices and PnL.
