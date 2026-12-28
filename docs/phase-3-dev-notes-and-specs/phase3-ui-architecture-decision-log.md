# Decision Log — Phase 3 UI Architecture (Three-Surface Model)

**Status:** Decided (2026-12-27). High-level architecture only. Per-page specs (Phase 3.1+)
reference this document for the "why."

**Context:** Phase 2 completed the data model and fact capture. Phase 3.0 shipped the read-only
JSON API (`/api/dashboard`, `/api/meta`) that exposes the service layer's authoritative figures.
Phase 3's objective is insights & visualization on top of that API. This log records how the UI
is structured to deliver it.

---

## Decision

Phase 3's UI is **three surfaces in one app**, sharing one navigation, one service layer, and one
"Latest snapshot" freshness header. The existing spreadsheet-style dashboard is **not** replaced; it
becomes one of the three views.

| Surface | Question it answers | Mode | Status |
|---|---|---|---|
| **Ledger** (current `127.0.0.1:8000`) | "Are the numbers correct?" | Dense table, verification | Exists; kept ~as-is |
| **Overview** (new) | "How is the portfolio doing overall?" | Portfolio-level charts | Phase 3.1 |
| **Portfolio Analyst** (new) | "What's inside the portfolio?" | Per-holding charts & reports | Phase 3.2+ |

One app, three views, navigable from a persistent top-level nav — not three standalone pages
reached by typing different URLs.

---

## Rationale

1. **Different jobs want different densities.** The ledger optimizes for precision and
   completeness (small type, many columns, nothing hidden) — it's where figures are verified
   against IBKR. Visualizations optimize for glanceability (whitespace, a few large shapes) — for
   scanning shape, weight, trend, concentration. Crammed onto one screen they undermine each
   other. "Is this correct?" and "what does this mean?" are different modes of looking.

2. **The pages share the Phase 3.0 service layer.** FastAPI renders each view from
   `build_dashboard_data()`. Overview and Portfolio Analyst embed the same data as JSON
   for chart rendering. Local agents use the read-only JSON API.

3. **This is the "first multi-view moment" flagged in Phase 2.** The growth chart forced the
   tabs/screens question and it was deferred. Phase 3 has five features plus the mock — a whole
   analysis surface, not one more panel. It needs room to grow; a deliberate nav built now is the
   seam every later analysis screen plugs into.

4. **Portfolio-level vs. position-level are genuinely different questions.** "How am I doing
   overall?" (trend, contributions, allocation, return) and "what's inside each holding?" (weights,
   roles, targets, per-name returns) are distinct enough to warrant their own screens rather than
   one long scroll.

---

## The three surfaces

### Ledger (kept)
The current dashboard. Dense, exact, every holding and number for verification and IBKR
reconciliation. Stays server-rendered HTML. Becomes *a* view, not *the* view. Essentially
untouched by Phase 3 beyond gaining shared navigation.

### Overview page (Phase 3.1) — the default front door
Portfolio-level health, read at a glance. Planned elements (detailed in the 3.1 spec):
- Balance trend (contributions + total value), timeframe options
- Contribution chart with a goal line (the first bounded slice of goal-tracking)
- Cash vs. stock allocation (must handle negative cash / margin — see open items)
- Return line (TWR), with benchmark overlays as a later stage (needs index data seeded)
- Navigation to the ledger (exact numbers) and the Portfolio Analyst (per-holding detail)

The app opens here: see the shape first, drill to detail when something prompts it.

### Portfolio Analyst (Phase 3.2+)
Per-holding breakdown and analysis. Planned to carry the weight bars (by value / by cost), ticker
roles, target weights, and per-position returns — the position-level half of the five Phase 3
features. The name signals analysis, not just a position list, and leaves room for the eventual
insight layer to live here. Detailed in its own later spec.

---

## Principles carried into every Phase 3 surface

- **One source of truth.** The service layer supplies the pages and the JSON API.
  Charts render the computed facts embedded in the page.
- **Local-first (Option B).** All surfaces are served locally, API bound to localhost. Nothing is
  exposed; brokerage data stays on the machine.
- **Shared chrome.** One navigation, one "Latest snapshot" header, consistent timeframe controls, so
  the three surfaces read as one app.
- **Ledger stays stable.** The verification view is not disturbed while the visual surfaces
  iterate — keeping the figures-you-trust screen steady.

---

## Open items (to settle in the 3.1 spec, not here)

- **CIBC trend history:** CIBC is a seeded snapshot with no daily history. Likely approach — run
  the total-value trend on IBKR's continuous daily NAV and show CIBC as a labeled current-value
  reference, rather than fabricating a flat CIBC line. Pin in 3.1.
- **Negative cash / margin:** a pie chart can't represent a negative slice. The cash-vs-stock
  element needs a non-pie fallback (e.g. a diverging/stacked bar) on margin days. Pin in 3.1.
- **Goal persistence:** the contribution goal line is the dashboard's first **write** path (a
  persisted goal value). Small, but the write path should be built deliberately. Detailed in 3.1.
- **Benchmark data:** SPY / NASDAQ overlays need index price history seeded into the Phase 2.6
  market-data layer (add the tickers; the mechanism already exists). Return (TWR) ships first;
  benchmarks are a stage-2 fast-follow.
- **Default view & nav shape:** overview as the default front door; persistent top-level nav
  across all three surfaces (confirm exact nav treatment in 3.1).

---

## Next

**Phase 3.1 — Overview Page spec**, detailing the four ready charts (trend, contributions+goal,
cash-vs-stock, TWR return), the timeframe controls, the navigation, and resolving the open items
above. Benchmarks called out as a stage-2 within it. Portfolio Analyst spec (3.2+) follows.
