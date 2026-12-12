import asyncio
import csv
import sqlite3
from io import BytesIO, StringIO
from pathlib import Path

import pytest
from fastapi import UploadFile

from app.db import init_db, transaction
from app.ingestion.cibc_csv import parse_cibc_holdings
from app.models import ParsedCashReport, ParsedDailyNav, ParsedInstrument, ParsedPositionValue, ParsedTransaction
from app.repository.cash import upsert_cash_balances
from app.repository.evidence import store_evidence
from app.repository.nav import upsert_daily_nav
from app.repository.observations import append_fx_rate
from app.repository.position_values import replace_cibc_holdings, upsert_position_values
from app.repository.positions import rebuild_derived_state
from app.repository.transactions import append_transactions
from app.routes.dashboard import templates, upload_cibc_holdings
from app.services.valuation import build_dashboard_data


FIXTURE = Path(__file__).with_name("fixtures") / "cibc_holdings.csv"


@pytest.fixture
def conn():
    with sqlite3.connect(":memory:") as connection:
        connection.row_factory = sqlite3.Row
        init_db(connection)
        yield connection
    connection.close()


def test_parse_cibc_holdings_with_currency_subtotals():
    snapshot = parse_cibc_holdings("\ufeff" + FIXTURE.read_text())
    positions = {position.symbol: position for position in snapshot.positions}
    assert snapshot.account_external_id == "00001234"
    assert snapshot.tax_type == "TFSA"
    assert snapshot.snapshot_date == "2026-11-20"
    assert snapshot.reported_at == "2026-11-20T00:00:00"
    assert snapshot.fx_rate_to_base == 1.434
    assert set(positions) == {"AMD", "SOFI", "RY"}
    amd = positions["AMD"]
    assert amd.quantity == 65
    assert amd.cost_basis_price == 161.9585
    assert amd.book_value_native == 10527.30
    assert amd.mark_price == 424.39
    assert amd.value_base == pytest.approx(39557.3919)
    assert positions["RY"].value_base == 275


def test_holdings_columns_can_be_reordered():
    original = FIXTURE.read_text()
    preamble, holdings = original.split("Asset type,", maxsplit=1)
    reordered = StringIO()
    csv.writer(reordered).writerows(
        [row[1], row[0], *row[2:]]
        for row in csv.reader(StringIO("Asset type," + holdings))
    )
    assert parse_cibc_holdings(preamble + reordered.getvalue()) == parse_cibc_holdings(original)


@pytest.mark.parametrize("change, error", [
    (lambda csv: csv.replace("27,645.35", "27,644.35"), "do not match"),
    (lambda csv: csv.replace('"Exchange rate","1 USD = 1.43400 CAD"', ""), "require"),
    (lambda csv: csv.replace("65,161.9585", "NaN,161.9585"), "quantity"),
    (lambda csv: csv.replace("Equities,USD,SOFI", "\nEquities,USD,SOFI"), "Unexpected data"),
])
def test_invalid_holdings_csv_is_rejected(change, error):
    with pytest.raises(ValueError, match=error):
        parse_cibc_holdings(change(FIXTURE.read_text()))


def test_upload_replaces_the_account_snapshot_and_preserves_it_on_bad_input(conn):
    snapshot_text = FIXTURE.read_text()

    def upload(csv_text):
        file = UploadFile(file=BytesIO(csv_text.encode("utf-8")), filename="holdings.csv")
        return asyncio.run(upload_cibc_holdings(file, conn=conn))

    assert upload(snapshot_text).status_code == 303
    assert upload(snapshot_text).status_code == 303
    assert conn.execute("SELECT COUNT(*) FROM position_values").fetchone()[0] == 3
    account = conn.execute("SELECT broker, external_id, tax_type FROM accounts").fetchone()
    assert tuple(account) == ("CIBC", "00001234", "TFSA")
    for table in ("lots", "transactions", "positions", "prices", "fx_rates", "daily_nav"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

    revised = snapshot_text.replace("November 20", "November 21")
    revised = revised.replace("27,645.35", "27,585.35").replace("10,567.30", "10,527.30")
    revised = "\n".join(line for line in revised.splitlines() if ",SOFI," not in line)
    for csv_text in (revised, snapshot_text, revised.replace("27,585.35", "27,600.00", 1)):
        assert upload(csv_text).status_code == 303

    assert [tuple(row) for row in conn.execute(
        "SELECT status FROM ingestion_runs ORDER BY id DESC LIMIT 3"
    )] == [("failed",), ("failed",), ("success",)]
    data = build_dashboard_data(conn)
    assert [row.symbol for row in data.holdings] == ["AMD", "RY"]
    assert [row.symbol for row in data.consolidated] == ["AMD", "RY"]
    assert data.account_summaries[0].snapshot_date == "2026-11-21"


@pytest.mark.parametrize("flex_mark, expected_price", [(13.75, 13.75), (None, 14.0)])
def test_cibc_snapshot_changes_weights_and_totals_without_changing_ibkr_returns(
    conn, flex_mark, expected_price,
):
    snapshot = parse_cibc_holdings(FIXTURE.read_text())
    append_transactions(conn, [
        ParsedTransaction(
            "2026-11-17", "IBKR", "U1", "RRSP", "RRSP", "DEPOSIT",
            100, "USD", "test", "d1",
        ),
        ParsedTransaction(
            "2026-11-18", "IBKR", "U1", "RRSP", "RRSP", "BUY", -100, "USD", "test", "b1",
            instrument=ParsedInstrument("EQUITY", "SOFI", "SOFI", "USD", conid="123"),
            quantity=10, price=10,
        ),
        ParsedTransaction(
            "2026-11-19", "IBKR", "U1", "RRSP", "RRSP", "DEPOSIT",
            10, "USD", "test", "d2",
        ),
    ])
    append_fx_rate(conn, "USDCAD", "2026-11-19", 1.25, "test")
    rebuild_derived_state(conn, "2026-11-19")
    upsert_position_values(conn, [
        ParsedPositionValue(
            "U1", "RRSP", "EQUITY", "SOFI", "SOFI", "USD", 140, 175, 1.25, 10, "123",
            mark_price=flex_mark, fifo_pnl_unrealized=50,
        ),
    ], "2026-11-19", "test")
    upsert_cash_balances(conn, [ParsedCashReport("U1", "RRSP", "USD", 10)], "2026-11-19", "test")
    upsert_daily_nav(conn, [
        ParsedDailyNav("U1", "RRSP", "2026-11-18", "CAD", 125),
        ParsedDailyNav("U1", "RRSP", "2026-11-19", "CAD", 187.5),
    ])
    conn.commit()
    before = build_dashboard_data(conn)
    with transaction(conn):
        replace_cibc_holdings(conn, snapshot, "2026-11-20T15:00:00")
    after = build_dashboard_data(conn)
    assert after.total_cad == pytest.approx(
        before.total_cad + sum(position.value_base for position in snapshot.positions)
    )
    cibc = next(account for account in after.account_summaries if account.account_broker == "CIBC")
    assert cibc.total_value_cad == pytest.approx(after.total_cad - before.total_cad)
    assert cibc.contributions_total_cad is cibc.simple_return_pct is cibc.twr_pct is None
    assert after.cash == before.cash
    assert after.contributions_total_cad == before.contributions_total_cad == 137.5
    assert after.simple_return_pct == before.simple_return_pct
    assert after.time_weighted_return_pct == before.time_weighted_return_pct == pytest.approx(40)
    assert after.contribution_wealth_points == before.contribution_wealth_points
    assert after.batch_pnl == before.batch_pnl
    assert after.has_mixed_snapshot_dates
    sofi = next(row for row in after.consolidated if row.symbol == "SOFI")
    assert len([row for row in after.holdings if row.symbol == "SOFI"]) == 2
    assert sofi.quantity == 14
    assert sofi.market_value == 200
    assert sofi.unrealized_pnl == 60
    assert sofi.pct_return_usd == pytest.approx(100 * 60 / 140)
    assert sofi.unrealized_pnl_cad is None
    assert sofi.price == expected_price
    assert sofi.price_source == "IBKR Flex"
    assert sofi.weight_by_value == pytest.approx((175 + 60 * 1.434) / after.positions_total_cad)
    amd = next(row for row in after.consolidated if row.symbol == "AMD")
    assert amd.unrealized_pnl == pytest.approx(17058.05)
    assert amd.value_source == "CIBC"
    assert amd.price == 424.39
    assert amd.price_source == "CIBC"
    assert len(after.holdings) == 4
    html = templates.get_template("dashboard.html").render(data=after)
    assert '<span class="muted">Holdings</span>\n        <strong>3</strong>' in html
    assert f'{expected_price:.2f} USD<br><small class="muted">IBKR Flex</small>' in html


def test_v12_migration_preserves_position_values_nav_and_flex_evidence(conn):
    upsert_position_values(conn, [
        ParsedPositionValue("U1", "RRSP", "EQUITY", "SOFI", "SOFI", "USD", 10, 12.5, 1.25, 1, "123"),
    ], "2026-11-19", "test")
    upsert_daily_nav(conn, [ParsedDailyNav("U1", "RRSP", "2026-11-19", "CAD", 12.5)])
    store_evidence(conn, "<FlexQueryResponse/>", "test", "api", "2026-11-19", None, "2026-11-20T00:00:00")
    conn.execute("ALTER TABLE position_values DROP COLUMN book_value_native")
    conn.execute("PRAGMA user_version = 12")
    conn.commit()

    init_db(conn)

    row = conn.execute("SELECT value_base, book_value_native FROM position_values").fetchone()
    assert tuple(row) == (12.5, None)
    assert conn.execute("SELECT nav FROM daily_nav").fetchone()[0] == 12.5
    assert conn.execute("SELECT COUNT(*) FROM evidence_store").fetchone()[0] == 1
