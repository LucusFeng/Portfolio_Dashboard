# Dev Spec — Phase 3.01: Repo Scaffolding for the Visualization UI (rev. 2)

## Scope

**Preparation only — no charts, no features, no new data.** This spec sets up the repo structure
so the Phase 3.1 Overview Page and later Portfolio Analyst drop into a prepared foundation instead
of inventing structure mid-feature. When this lands, the app has three navigable surfaces wired
together (one of them new-but-empty), a static-asset pipeline, a shared design system, and a
shared nav — ready for charts to be added with zero plumbing work.

Think of it as laying the floor and running the wiring before furnishing the rooms.

**This is Option A from the UI architecture decision log:** same repo, added routes + templates +
a `static/` dir, one app, one localhost origin (no CORS), ledger untouched.

### What changed in rev. 2 (two clarifications locked)

1. **Rendering is server-side, like the ledger — NOT client-fetch.** The new pages get their data
   in-process from `build_dashboard_data()` and **embed it in the template**, exactly as
   `dashboard.py` does today. The browser does NOT `fetch('/api/dashboard')` to render a page. The
   only client-side JS is the chart library drawing from the embedded data (3.1).
2. **Each view has its own URL** (per-view server routes), not one URL with JS swapping views. No
   SPA, no client router, no build step.

**The JSON API (`/api/dashboard`, `/api/meta`) stays — but it is the agent / external surface
(you as the insight agent, Muse), NOT the data path for the app's own pages.** This is the
distinction rev. 1 blurred: the API decouples *external consumers* from raw SQLite; the pages
themselves render server-side in-process like the ledger.

---

## Guiding constraints (from the decision log)

- **One app, three surfaces, one nav, one "Latest snapshot" header.**
- **Ledger stays stable.** The existing `templates/dashboard.html` (394 lines, inline styles) and
  `app/routes/dashboard.py` are **not refactored.** The ledger only *gains* the shared nav; its
  table markup, inline styles, and logic are left alone.
- **Same-origin, localhost-only.** Everything served by one `uvicorn` on `127.0.0.1:8000`. No
  CORS, no second process, no bundler, no SPA framework.
- **No re-derivation.** Nothing computes portfolio numbers in the browser; pages render from the
  service layer's `build_dashboard_data()` object server-side.

---

## Rendering model (the core of rev. 2)

**Mirror the ledger's pattern.** `dashboard.py` today does:
`build_dashboard_data(conn)` → `TemplateResponse("dashboard.html", {data})` → finished HTML.

The new pages do the **same thing** with their own templates:
- The route calls `build_dashboard_data(conn)` (same service-layer call, same object).
- It passes that object into the page template.
- The template **embeds the data** for the charts — as a single
  `<script id="page-data" type="application/json">{{ page_data | tojson }}</script>` block.
  The data is **present in the page on first render** — no fetch, no loading
  state, no empty flash.
- In 3.1, the chart JS reads `JSON.parse(document.getElementById('page-data').textContent)` and
  draws. That is the ONLY client-side data handling, and it reads embedded server data, never an
  endpoint.

Why this over client-fetch: one round-trip instead of two; consistent with the existing ledger;
the chart draws the service layer's exact object (zero drift); and the data is T-1 (refreshed once
daily) so there is nothing to live-poll that would justify a fetch model.

**Serialization reuse:** the API already serializes `DashboardData` via `asdict` (Phase 3.0). The
page can reuse the same serialization to produce its embedded JSON — one serialization path, so
the embedded page data and the API data are identical by construction. (Factor the `asdict`
conversion into a small shared helper if convenient; not required.)

---

## URLs & routing (the second clarification)

Each view is its own server route returning its own server-rendered HTML. Normal page navigation
between them via the shared nav — bookmarkable, back/forward-friendly, refresh-safe.

**Routing for 3.01 (ledger stays at `/` — see rationale below):**
| View | URL | Route file |
|---|---|---|
| Ledger | `/` | `dashboard.py` (existing, unchanged path) |
| Overview | `/overview` | `pages.py` (new) |
| Portfolio Analyst | `/analyst` | `pages.py` (new) |

Existing `/landing` bookmarks redirect to `/overview`.

- **The ledger keeps `/` for now; Overview is served at `/overview`.** The decision log makes Overview
  the eventual default front door, but the swap is **deferred until Overview has its first working
  chart (Phase 3.1)** — for two concrete reasons found in the code:
  1. **It is not a one-line change.** `app/routes/dashboard.py` has **11 `RedirectResponse("/")`
     calls** — every upload / refresh / reset POST handler (refresh transactions, refresh
     market-data, refresh prices, refresh reference, upload CIBC, upload flex, reset-db, etc.)
     redirects back to `/` to show the updated ledger. Moving the ledger off `/` means auditing and
     repointing all 11 to `/ledger`.
  2. **Worse interim UX.** Until Overview actually renders a chart, making it `/` means every
     post-upload redirect would land the user on an **empty placeholder page** instead of the
     ledger they just refreshed data into — the opposite of the intended workflow.
- So 3.01 leaves the ledger's route, its 11 redirects, and the user's `:8000`→ledger muscle memory
  **untouched.** Overview and Analyst are purely additive at their own paths.
- **The default-swap is a deliberate Phase 3.1 step, not a mechanical one.** When Overview earns
  `/`, the redirect targets become a UX decision made with real pages in hand — some handlers
  likely *should* still return to `/ledger` (after an upload you want to verify numbers on the
  ledger, not see a chart), others might go to Overview. That judgment is made then, not pre-committed
  now.
- **No SPA / client router.** Clicking a nav link loads that URL fresh from the server. Deep links
  like a future `/analyst/<symbol>` stay open as a natural extension, but are out of scope here.

---

## Part 1 — Static asset pipeline

Create a `static/` directory and mount it so FastAPI serves CSS/JS as real files (charts need JS +
CSS as files, not inline).

`app/main.py`:
```python
from fastapi.staticfiles import StaticFiles
app.mount("/static", StaticFiles(directory="static"), name="static")
```
Mount once, alongside the existing `include_router` calls.

Directory to create (placeholder files so the structure is real and committed):
```
static/
  css/
    tokens.css        # shared design system (Part 2)
    app.css           # shared chrome: nav, header, page shell/layout
  js/
    charts/           # empty placeholder (.gitkeep) — chart modules land here in 3.1
  vendor/             # chart library lands here in 3.1 (empty placeholder now, .gitkeep)
```
- Track `static/` in git (front-end source, not generated data) — do NOT gitignore it. `.gitkeep`
  in empty dirs so they commit.
- **No `api.js` / fetch helper.** (Removed from rev. 1.) Pages render server-side; there is no
  page-level data fetch to abstract. If a future surface genuinely needs client-side polling,
  that's a later, deliberate addition — not part of the foundation.

---

## Part 2 — Shared design system (`tokens.css`)

The ledger already defines a `:root` token block inline (`--bg`, `--panel`, `--ink`, `--accent`,
`--profit`, `--loss`, etc.). **Copy those exact tokens into `static/css/tokens.css`** as the single
source of design truth for the new surfaces, so Overview, Portfolio Analyst, and the shared nav
share one palette and don't drift.

- Same hex values, verbatim — this de-duplicates, it does not restyle.
- Add tokens the charts will need so they exist from day one (placeholder values the 3.1 chart spec
  refines): a categorical series palette (`--series-1..--series-6`), a gridline color (`--grid`),
  and spacing-scale vars if not already present.
- **The ledger keeps its own inline styles** for its table — do NOT remove them, do NOT change its
  appearance. `tokens.css` is where the NEW surfaces (and the shared nav) get tokens; the ledger is
  left visually identical. (Converging the ledger onto `tokens.css` later is optional and must not
  alter its look.)

`app.css` holds shared chrome styles (nav bar, "Latest snapshot" header strip, the page
shell/container the new surfaces sit in). Layout-level only — no chart styling yet.

---

## Part 3 — Page routes + shells

`app/routes/pages.py` (new) — the visualization pages, separate from the ledger route so
`dashboard.py` adds the Ledger active state to the template context.
```python
from dataclasses import asdict
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from app.config import get_settings
from app.repository.db import read_snapshot
from app.services.valuation import build_dashboard_data

router = APIRouter()
templates = Jinja2Templates(directory="templates")

def _render_page(request: Request, active: str):
    with read_snapshot(get_settings().database_path) as conn:
        data = build_dashboard_data(conn)
    return templates.TemplateResponse(
        request, f"{active}.html", {"active": active, "page_data": asdict(data)},
        headers={"Cache-Control": "no-store"},
    )

@router.get("/overview", response_class=HTMLResponse)
def overview(request: Request):
    return _render_page(request, "overview")

@router.get("/analyst", response_class=HTMLResponse)
def analyst(request: Request):
    return _render_page(request, "analyst")
```
Mount in `main.py` with `app.include_router(pages_router)`.

> For 3.01 the pages render **empty labeled placeholder regions** — they receive `data` but don't
> chart it yet. Passing `data` now proves the server-embed path end to end (the template can embed
> it in the `<script id="page-data">` block even while the chart regions are empty), so 3.1 only
> has to add the drawing.

New templates:
```
templates/
  _base.html          # shared <head> (links tokens.css + app.css), nav include, content block
  _nav.html           # shared nav partial (Part 5)
  overview.html        # extends _base; labeled empty chart regions; embeds page-data
  analyst.html        # extends _base; labeled empty regions; embeds page-data
  dashboard.html      # ledger — unchanged EXCEPT it includes _nav (Part 5)
```
- `overview.html` renders titled, bordered **empty placeholder regions** matching the planned
  layout ("Balance Trend", "Contributions", "Cash vs. Stock", "Return") — visible, verifiable
  scaffolding with no chart code. `analyst.html` similarly ("Weight by Value", "Weight by Cost",
  etc. as placeholders).
- Both pages use the shared base template to embed `page_data` with Jinja's `tojson` filter.
- The Ledger includes `_nav.html` and links `app.css` for the scoped navigation styles.

---

## Part 4 — Shared navigation (`_nav.html`) + "Latest snapshot" header

The nav is what makes three surfaces read as one app.

`templates/_nav.html` — a top nav bar with three links: **Ledger** (`/`), **Overview** (`/overview`),
**Portfolio Analyst** (`/analyst`). The `active` context var (passed by each route) highlights the
current one (server-side class, no JS needed). Styled via `app.css`. (The ledger route must also
pass `active="ledger"` into its `TemplateResponse` context so the nav highlights correctly — a
one-key addition to the existing ledger route, not a restructure.)

- Include `_nav.html` in all three templates (overview, analyst, and dashboard.html).
- **Data-as-of header:** `app.css` defines a header strip; the new pages populate it **server-side
  from the embedded data** — `page_data.as_of_date` and the freshness flags
  (`has_mixed_snapshot_dates`, `has_pending_cad_pnl`) rendered by Jinja, same values the ledger
  shows. No `/api/meta` fetch needed (the data is already in hand from `build_dashboard_data`).
  Consistent freshness signal across all three surfaces.

(No `nav.js` needed — active state is server-rendered. Keep JS out of the foundation entirely;
it arrives with the charts in 3.1.)

---

## The JSON API's role (unchanged, re-scoped for clarity)

`/api/dashboard` and `/api/meta` ship as-is from Phase 3.0. **Their consumer is the agent / Muse
layer, not the app's own pages.** An external agent can't read a server-rendered page's embedded
data, so it needs the JSON endpoint; the pages, running in-process, don't. Keep the endpoints,
keep their tests, and treat them as the external read surface. (This spec adds nothing to them.)

---

## What this spec explicitly does NOT do

- No charts, no chart library choice (3.1 picks the lib → `vendor/`).
- **No client-side data fetching / no `api.js`** — pages render server-side.
- **No SPA, no client router, no build step.**
- No new API endpoints, no new data, no DB changes, no new tables, no write features.
- No restyle of the ledger's table; no removal of its inline styles; no change to its appearance.
- No feature logic in `overview.html` / `analyst.html` — labeled empty shells that embed data.

---

## Tests / Verification

- **App boots** with the new router + static mount; existing suite stays green (87 tests) — all
  changes additive. The ledger stays at `/`, so no existing route test changes and the 11 redirects
  are untouched.
- **Routes resolve:** `GET /` returns the ledger table intact, now with the shared nav. `GET
  /overview` returns Overview (200 HTML, nav, labeled placeholder regions, embedded `page-data` script
  present). `GET /analyst` returns Analyst (200, same shape).
- **Redirects unchanged:** an upload/refresh/reset POST still redirects to `/` and shows the ledger
  (the 11 `RedirectResponse("/")` calls are not touched).
- **Server-embed works:** the Overview/Analyst HTML contains the `<script id="page-data">` block
  with real JSON (as-of date, totals) — proving data reaches the page without a fetch.
- **Static served:** `GET /static/css/tokens.css`, `/static/css/app.css` return 200, correct
  content types.
- **Ledger unchanged visually:** its table/numbers render exactly as before; only the nav bar is
  added above it; token extraction didn't change its look.
- **Nav active state:** each page highlights its own link (server-rendered).
- **Data-as-of parity:** the strip on Overview/Analyst shows the same `as_of_date` as the ledger,
  rendered from embedded data (no `/api/meta` call).
- Add `tests/test_pages.py`: `/overview` and `/analyst` return 200, contain their placeholder
  headings, the nav, and a `page-data` script; `/` still returns the ledger with its table and now
  the nav.

## Done =

Opening `127.0.0.1:8000` shows the **ledger** exactly as today, now with a shared top nav that links
to **Overview** (`/overview`) and **Portfolio Analyst** (`/analyst`) — each a server-rendered page
with empty, labeled chart regions and its data already embedded. A shared "Latest snapshot" strip and
`static/` serving the shared CSS are in place. Uploads/refreshes still redirect to `/` and show the
ledger (11 redirects untouched). No fetch, no SPA, no charts yet — Phase 3.1 fills the Overview
placeholders by drawing from the already-embedded `page-data`, and the default-swap (Overview → `/`,
with the redirect-target decisions it entails) happens then, deliberately, once Overview has a working
chart.

---

## Deferred to Phase 3.1 (recorded so it isn't lost)

**Make Overview the default front door** (`/` → Overview, ledger → `/ledger`). Deferred because the
ledger's 11 `RedirectResponse("/")` handlers must be repointed and, until Overview renders a chart,
`/` → Overview would land post-upload redirects on an empty page. When done in 3.1, decide
per-handler whether it returns to `/ledger` (verify numbers after an upload) or Overview — a UX call
made with real pages in hand.
