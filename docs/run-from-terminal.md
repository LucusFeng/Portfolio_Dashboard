# Run The App From Terminal

This guide starts from a fresh Terminal window and is written for this project on your
Mac. It also handles the common Anaconda issue where `(base)` steals the `python` command.

## 1. Open Terminal And Go To The Project

```bash
cd /Users/lukefeng/Code/Portfolio_Dashboard
```

Confirm you are in the right folder:

```bash
pwd
ls
```

You should see files like:

```text
README.md
app
docs
requirements.txt
tests
```

## 2. Leave Anaconda Base If It Is Active

If your prompt shows `(base)`, run:

```bash
conda deactivate
```

If `(base)` is still visible, run it one more time:

```bash
conda deactivate
```

It is okay if Terminal says there is no active conda environment.

## 3. Create Or Recreate The Virtual Environment

Use your installed Python 3.14:

```bash
rm -rf .venv
/usr/local/bin/python3.14 -m venv .venv
```

Activate it:

```bash
source .venv/bin/activate
```

Your prompt should now show:

```text
(.venv)
```

## 4. Confirm Python Is Coming From `.venv`

Run:

```bash
which python
python --version
```

You want something like:

```text
/Users/lukefeng/Code/Portfolio_Dashboard/.venv/bin/python
Python 3.14.x
```

If you see Anaconda instead, run:

```bash
conda deactivate
source .venv/bin/activate
which python
```

Do not continue until `which python` points inside this project’s `.venv`.

## 5. Install Dependencies

```bash
python -m pip install --upgrade pip setuptools wheel
python -m pip install -r requirements.txt
```

Use `python -m pip` instead of plain `pip`; it guarantees you install packages into the
same Python environment that will run the app.

## 6. Run The Tests

```bash
python -m pytest -q
```

Expected result is a passing test suite. The exact count will change as the app grows; the
important part is that pytest finishes without failures.

```text
passed
```

If you see `ModuleNotFoundError: No module named 'app'`, confirm this file exists:

```bash
ls pytest.ini
```

Then make sure you are running tests from the project root:

```bash
pwd
```

It should be:

```text
/Users/lukefeng/Code/Portfolio_Dashboard
```

## 7. Create A Minimal `.env`

Create a local `.env` file:

```bash
touch .env
```

Open it in your editor and add:

```bash
DATABASE_PATH=data/portfolio.sqlite3
MANUAL_USDCAD_RATE=1.35
IBKR_GATEWAY_BASE_URL=https://localhost:5000/v1/api
```

You can add IBKR Flex credentials later. For a quick local test, the sample CIBC CSV is
enough.

Important: this repo now lives outside Desktop/iCloud. Keep using:

```text
/Users/lukefeng/Code/Portfolio_Dashboard
```

The old Desktop copy had iCloud/File Provider read timeouts in `.git/objects`, so do not use
that folder for Git work.

## 8. Start The App

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Expected output includes:

```text
Uvicorn running on http://127.0.0.1:8000
Application startup complete.
```

Leave this Terminal window open while using the app.

## 9. Open The Dashboard

Open this URL in your browser:

```text
http://127.0.0.1:8000
```

You should see the dashboard.

### Read the JSON API

```bash
curl --fail http://127.0.0.1:8000/api/meta
curl --fail http://127.0.0.1:8000/api/dashboard
```

`/api/meta` returns snapshot dates, data-quality flags, run messages, and the database schema
version. `/api/dashboard` returns the facts behind the dashboard. Keep the server bound to
`127.0.0.1`. The API has no authentication and is intended for clients running on your machine.
See the [Phase 3.0 API spec](phase-3-dev-notes-and-specs/phase3.0-json-api-foundation-spec.md)
for units and coverage.

## 10. Quick Test With Sample CIBC CSV

On the dashboard:

1. Find **Upload CIBC CSV**.
2. Choose:

```text
tests/fixtures/cibc_transactions.csv
```

3. Submit the upload.

The dashboard should refresh and show sample TFSA/CIBC data. Some prices may be missing
because the sample CIBC rows do not have IBKR `conid` values for price lookup yet.

## 11. Stop The App

Go back to the Terminal window running Uvicorn and press:

```text
CTRL+C
```

## 12. Run It Again Later

Next time, you do not need to recreate `.venv` unless something breaks. Use:

```bash
cd /Users/lukefeng/Code/Portfolio_Dashboard
conda deactivate
source .venv/bin/activate
which python
python -m pytest -q
python -m uvicorn app.main:app --reload
```

## Common Problems

### `python` points to Anaconda

Problem:

```text
/Users/lukefeng/opt/anaconda3/bin/python
```

Fix:

```bash
conda deactivate
source .venv/bin/activate
which python
```

### `python3.12: command not found`

You do not need Python 3.12. Use Python 3.14:

```bash
/usr/local/bin/python3.14 -m venv .venv
```

### Port 8000 Is Already In Use

Run on another port:

```bash
python -m uvicorn app.main:app --reload --port 8001
```

Then open:

```text
http://127.0.0.1:8001
```

### Reset The Local Dev Database

The dashboard has a **Reset DB** button for development. Prefer that button when the app is
running, because it resets tables and records a visible `dev_reset` run.

If you need to reset from Terminal, this deletes local app data and lets SQLite rebuild cleanly:

```bash
rm -f data/portfolio.sqlite3
python -m uvicorn app.main:app --reload
```

The current schema keeps cash out of synthetic `CASH:*` positions. Cash appears in its own
dashboard section from IBKR `CashReportCurrency endingCash`, while dated
`CashTransactions` drive the contributions series.

Cash display is broker-balance-first: `CashReportCurrency endingCash` is the source of truth,
and Net Cash CAD is calculated from CAD cash plus signed USD cash using the latest Flex
`fxRateToBase` from USD position values.

### IBKR Flex API Timing

The IBKR Flex Web Service should be treated as an end-of-day batch source, not a real-time
intraday API. Manual XML upload is still the most reliable development path when IBKR returns
temporary statement-generation errors.

Dashboard refresh controls:

- **Refresh all**
- **Refresh login1**
- **Refresh login2**
- **Upload Flex XML**

Useful `.env` knobs:

```bash
IBKR_FLEX_INTER_LOGIN_DELAY_SECONDS=15
IBKR_FLEX_REFRESH_COOLDOWN_SECONDS=60
```

The shorter aliases also work:

```bash
IBKR_FLEX_INTER_LOGIN_DELAY_SEC=15
IBKR_FLEX_REFRESH_COOLDOWN_SEC=60
```

If you see:

```text
ErrorCode=1001
Statement could not be generated at this time. Please try again shortly.
```

wait and try again later, or manually download the Flex XML from IBKR and use **Upload Flex
XML**. Resetting the local DB does not reset IBKR's server-side statement-generation timing.

### IBKR Flex Certificate Error

If **Refresh transactions** records an error like:

```text
CERTIFICATE_VERIFY_FAILED
```

make sure dependencies are installed in the active `.venv`:

```bash
source .venv/bin/activate
python -m pip install -r requirements.txt
```

The app uses `certifi` for IBKR Flex HTTPS certificate verification. Restart Uvicorn after
installing dependencies.

### Broker Positions Imported But Derived Quantity Is Zero

If the dashboard says something like:

```text
Parsed 0 transactions/7 broker positions
```

then IBKR returned open positions, but the Flex report did not include parseable historical
trades/cash flows. Because this app is transaction-first, derived positions remain zero
until trades and cash flows are present.

Fix this in IBKR Flex Query setup:

- Include **Trades** or **Executions**.
- Include **Cash Transactions** for dated contributions.
- Include **Cash Report / CashReportCurrency** for broker cash balances.
- Include **Open Positions** for reconciliation.
- Use a date range that covers the history needed to reconstruct current holdings, not
  only today or the current statement period.

After updating the Flex query, reset the dev database and refresh again:

```bash
rm -f data/portfolio.sqlite3
python -m uvicorn app.main:app --reload
```
