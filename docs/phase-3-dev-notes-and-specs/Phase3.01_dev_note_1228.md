# Phase 3.01 Dev Note 1228 - Visualization UI Scaffolding

Date: 2026-12-28

Implemented the [Phase 3.01 scaffolding spec](phase3.01-repo-scaffolding-spec.md)
and updated the [UI architecture decision log](phase3-ui-architecture-decision-log.md).
The three views now share navigation and a consistent snapshot date.

## Pages and Navigation

- **Ledger** at `/` remains the default view. Uploads, refreshes, and resets return
  here so the result is visible alongside the account tables.
- **Overview** at `/overview` reserves space for Balance Trend, Contributions,
  Cash vs. Stock, and Return. The original `/landing` URL redirects to `/overview`.
- **Portfolio Analyst** at `/analyst` reserves space for Weight by Value, Weight by
  Cost, and Return by Holding.

The shared `_nav.html` template marks the active link with `aria-current="page"`.
The chart regions are labeled placeholders for future work. Phase 3.1 will revisit
the default route once Overview has its first working chart.

## Rendering and Assets

The two new routes read one SQLite snapshot and call `build_dashboard_data()`.
The shared `_base.html` template uses that result for the **Latest snapshot** header,
mixed-date and pending-PnL flags, and the embedded `page-data` JSON block.

`dataclasses.asdict` supplies the full payload and Jinja's `tojson` filter escapes
broker text safely. Future charts can read this block directly. Local agents use
the [Phase 3.0 JSON endpoints](Phase3.0_dev_note_1225.md).

FastAPI serves shared styles from `/static`. The new pages use `tokens.css` and
`app.css`. The Ledger uses the shared navigation styles alongside its inline table
styles. The `static/js/charts/` and `static/vendor/` directories are ready for Phase 3.1.

## Local Check

With the dashboard running, open the [Ledger](http://127.0.0.1:8000/),
[Overview](http://127.0.0.1:8000/overview), or
[Portfolio Analyst](http://127.0.0.1:8000/analyst).

## Verification

The full suite passed 90 tests after the rename. Page tests checked navigation,
snapshot dates, stylesheet delivery, the bookmark redirect, and a failed upload
returning to the Ledger. Both embedded payloads matched `/api/dashboard` field
for field, including a test holding name containing `</script>`.
