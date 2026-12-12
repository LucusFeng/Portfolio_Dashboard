# Phase 2.6 Dev Note 1212 - EOD Market Data and Reconciliation

Date: 2026-12-12

Implemented the EOD market-data layer from the [Phase 2.6 spec](phase2.6_eod-market-data-layer-spec.md),
building on the [Phase 2.5 CIBC seed](Phase2.5_dev_note_1212.md).

## Market Data and Refresh

- Schema v14 adds `market_data_eod` for Yahoo daily OHLCV, adjusted close, and split
  ratios, keyed by canonical instrument and trading date. Refresh retains history,
  uses a seven-day overlap, and backfills gaps per instrument.
- **Refresh all** commits Flex ingestion first. Automatic CIBC repricing requires
  every configured login to return the same dated close. A dated statement can
  qualify with zero positions. **Refresh market data** uses the shared close from
  stored Flex statements. The legacy **Refresh prices** button was removed.
- CIBC keeps its seeded quantities and exact book values. Accepted market marks
  store the actual trading date and FX source against the active seed. On a mixed
  Flex run or an unavailable close, CIBC keeps its last usable valuation. The
  exchange calendar determines the previous session for a weekend or holiday.
  A detected split flags the holding for a fresh CSV.
- Flex supplies IBKR valuations, PnL, and the consolidated displayed price for
  shared listings. Yahoo raw closes are compared against each IBKR holding's
  own Flex date and quote currency. **IBKR Price Checks** shows differences over
  1% and missing comparable closes.

## CAD PnL

- CIBC native unrealized PnL equals `quantity * close - book value`. For a USD
  holding with a confirmed market close, CAD PnL equals native PnL multiplied by
  the Flex USD/CAD rate for that price date.
- Consolidated CAD PnL sums the CAD unrealized PnL reported by each IBKR account
  and CIBC's converted PnL. A missing component leaves the consolidated amount
  unavailable. The CSV FX fallback applies to CIBC market value. Display uses the
  existing PnL columns and colors.

## Holdings and Status Fixes

- Schema v15 uses saved Flex evidence to restore the latest complete Open Positions
  list per IBKR account. New complete reports replace that list, so exited positions
  disappear from current holdings while historical valuations and evidence are
  preserved. Reports without an Open Positions section retain the prior list.
- Local validation confirmed that CRM, DRAM, and NFLX disappeared and NVDA remained
  as the CIBC holding.
- **Different account marks** flags a same-date spread of at least one cent per
  share in the holding's currency. **Mixed mark dates** still flags different
  valuation dates regardless of the price spread.

## Verification

The regression suite passed 84 tests. A local HTTP smoke test used live Yahoo data
with simulated Flex statements. Read-only checks against the local portfolio verified
the exited positions and the removal of seven sub-cent warnings. The dashboard
follow-ups were also verified by the user.
