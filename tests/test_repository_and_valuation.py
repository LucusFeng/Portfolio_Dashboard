import sqlite3
from pathlib import Path

from app.db import init_db
from app.ingestion.cibc_csv import parse_cibc_transactions
from app.ingestion.ibkr_flex import parse_flex_change_in_nav, parse_flex_daily_nav, parse_flex_transactions
from app.models import ParsedCashReport, ParsedDailyNav, ParsedInstrument, ParsedPositionValue, ParsedTransaction
from app.repository.cash import upsert_cash_balances
from app.repository.db import SCHEMA_VERSION
from app.repository.evidence import get_evidence, list_evidence, store_evidence
from app.repository.instruments import upsert_instrument
from app.repository.nav import daily_nav_series, latest_nav_summary, upsert_daily_nav, upsert_nav_summary
from app.repository.observations import append_fx_rate, append_price, instruments_for_price_refresh
from app.repository.position_values import latest_position_values, upsert_position_values
from app.repository.positions import rebuild_derived_state
from app.repository.transactions import append_transactions
from app.services.batch_pnl import get_batch_pnl
from app.services.cash import get_cash
from app.services.growth import get_contribution_wealth_series
from app.services.nav import compute_twr, contribution_cashflows_cad, get_consolidated_twr
from app.services.valuation import build_dashboard_data


def memory_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def store_statement_fx(conn, fx_rate: float, snapshot_date: str = "2026-06-15", value_base: float = 0.0):
    upsert_position_values(
        conn,
        [
            ParsedPositionValue(
                "UFX",
                "FX Seed",
                "EQUITY",
                "FXSEED",
                "FX SEED",
                "USD",
                value_native=0,
                value_base=value_base,
                fx_rate_to_base=fx_rate,
                quantity=1 if value_base else 0,
                conid="FXSEED",
                mark_price=0,
            )
        ],
        snapshot_date,
        "test-fx",
    )



def test_nav_summary_and_daily_nav_upsert_are_idempotent():
    conn = memory_db()
    xml_text = Path("docs/phase-2-dev-notes-and-specs/new_flex_sample_v2.xml").read_text()
    summaries = parse_flex_change_in_nav(xml_text)
    daily = parse_flex_daily_nav(xml_text)

    assert upsert_nav_summary(conn, summaries, "hash1", "2026-09-12T12:00:00") == 1
    assert upsert_daily_nav(conn, daily, "hash1", "2026-09-12T12:00:00") == 183
    assert upsert_nav_summary(conn, summaries, "hash1", "2026-09-12T12:01:00") == 1
    assert upsert_daily_nav(conn, daily, "hash1", "2026-09-12T12:01:00") == 183
    conn.commit()

    nav_rows = daily_nav_series(conn)
    summary_rows = latest_nav_summary(conn)

    assert len(nav_rows) == 183
    assert len(summary_rows) == 1
    assert summary_rows[0]["twr"] == 29.009709458
    assert nav_rows[-1]["nav"] == summary_rows[0]["ending_value"]
    assert nav_rows[-1]["content_hash"] == "hash1"


def test_compute_twr_skips_prefunding_and_returns_best_effort_percentage():
    nav_series = [
        ("2026-01-01", 0),
        ("2026-01-02", 1000),
        ("2026-01-03", 1100),
        ("2026-01-04", 1210),
    ]
    cash_flows = [("2026-01-02", 1000)]

    assert round(compute_twr(nav_series, cash_flows), 6) == 21.0


def test_dashboard_exposes_return_weight_and_nav_metrics():
    conn = memory_db()
    append_fx_rate(conn, "USDCAD", "2026-06-15", 1.35, "test")
    append_transactions(
        conn,
        [
            ParsedTransaction(
                txn_date="2026-06-10",
                broker="IBKR",
                account_external_id="U111111",
                account_label="RRSP",
                tax_type="RRSP",
                txn_type="BUY",
                quantity=10,
                price=100,
                amount=-1000,
                currency="USD",
                source="test",
                external_id="T1",
                instrument=ParsedInstrument("EQUITY", "AAPL", "APPLE INC", "USD", "265598"),
                trade_cost=1000,
            ),
            ParsedTransaction(
                txn_date="2026-06-10",
                broker="IBKR",
                account_external_id="U111111",
                account_label="RRSP",
                tax_type="RRSP",
                txn_type="DEPOSIT",
                amount=1350,
                currency="CAD",
                source="test",
                external_id="C1",
            ),
        ],
    )
    rebuild_derived_state(conn, "2026-06-15")
    upsert_position_values(
        conn,
        [
            ParsedPositionValue(
                "U111111",
                "RRSP",
                "EQUITY",
                "AAPL",
                "APPLE INC",
                "USD",
                value_native=1200,
                value_base=1620,
                fx_rate_to_base=1.35,
                quantity=10,
                conid="265598",
                mark_price=120,
                fifo_pnl_unrealized=270,
            )
        ],
        "2026-06-15",
        "test",
    )
    upsert_cash_balances(conn, [ParsedCashReport("U111111", "RRSP", "CAD", 0)], "2026-06-15", "test")
    upsert_nav_summary(
        conn,
        [
            parse_flex_change_in_nav(
                '<FlexQueryResponse><ChangeInNAV accountId="U111111" acctAlias="RRSP" currency="CAD" '
                'fromDate="20260101" toDate="20260615" twr="12.5" endingValue="1620" depositsWithdrawals="1350" /></FlexQueryResponse>'
            )[0]
        ],
        "hash",
        "2026-06-15T23:00:00",
    )
    conn.commit()

    data = build_dashboard_data(conn)
    holding = data.holdings[0]

    assert round(holding.pct_return_usd, 2) == 20.0
    assert holding.weight_by_value == 1.0
    assert holding.weight_by_cost == 1.0
    assert data.consolidated[0].pct_return_usd == holding.pct_return_usd
    assert data.account_summaries[0].twr_pct == 12.5
    assert data.account_summaries[0].cash_value_cad == 0
    assert data.account_summaries[0].total_value_cad == 1620
    assert data.account_summaries[0].contributions_total_cad == 1350
    assert round(data.account_summaries[0].simple_return_pct, 2) == 20.0
    assert round(data.simple_return_pct, 2) == 20.0


def test_dashboard_simple_return_is_scoped_by_account_and_includes_cash():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction(
                txn_date="2026-06-01",
                broker="IBKR",
                account_external_id="U1",
                account_label="RRSP",
                tax_type="RRSP",
                txn_type="DEPOSIT",
                amount=1000,
                currency="CAD",
                source="test",
                external_id="D1",
            ),
            ParsedTransaction(
                txn_date="2026-06-01",
                broker="IBKR",
                account_external_id="U2",
                account_label="Margin",
                tax_type="Taxable",
                txn_type="DEPOSIT",
                amount=500,
                currency="CAD",
                source="test",
                external_id="D2",
            ),
        ],
    )
    upsert_position_values(
        conn,
        [
            ParsedPositionValue(
                "U1", "RRSP", "EQUITY", "AAA", "AAA INC", "CAD",
                value_native=1100, value_base=1100, fx_rate_to_base=1,
                quantity=10, conid="1", mark_price=110,
            ),
            ParsedPositionValue(
                "U2", "Margin", "EQUITY", "BBB", "BBB INC", "CAD",
                value_native=600, value_base=600, fx_rate_to_base=1,
                quantity=10, conid="2", mark_price=60,
            ),
        ],
        "2026-06-15",
        "test",
    )
    upsert_cash_balances(
        conn,
        [
            ParsedCashReport("U1", "RRSP", "CAD", 100),
            ParsedCashReport("U2", "Margin", "CAD", 0),
        ],
        "2026-06-15",
        "test",
    )
    conn.commit()

    data = build_dashboard_data(conn)
    accounts = {row.account_label: row for row in data.account_summaries}

    assert accounts["RRSP"].cash_value_cad == 100
    assert accounts["RRSP"].total_value_cad == 1200
    assert accounts["RRSP"].contributions_total_cad == 1000
    assert round(accounts["RRSP"].simple_return_pct, 2) == 20.0
    assert accounts["Margin"].total_value_cad == 600
    assert accounts["Margin"].contributions_total_cad == 500
    assert round(accounts["Margin"].simple_return_pct, 2) == 20.0
    assert data.total_cad == 1800
    assert data.contributions_total_cad == 1500
    assert round(data.simple_return_pct, 2) == 20.0


def test_dashboard_simple_return_is_zero_safe_and_suppressed_without_fx():
    zero_conn = memory_db()
    upsert_cash_balances(
        zero_conn,
        [ParsedCashReport("U1", "RRSP", "CAD", 100)],
        "2026-06-15",
        "test",
    )
    zero_conn.commit()

    zero_data = build_dashboard_data(zero_conn)
    assert zero_data.account_summaries[0].simple_return_pct is None
    assert zero_data.simple_return_pct is None

    missing_fx_conn = memory_db()
    append_transactions(
        missing_fx_conn,
        [
            ParsedTransaction(
                txn_date="2026-06-01",
                broker="IBKR",
                account_external_id="U2",
                account_label="Margin",
                tax_type="Taxable",
                txn_type="DEPOSIT",
                amount=1000,
                currency="USD",
                source="test",
                external_id="D3",
            )
        ],
    )
    upsert_cash_balances(
        missing_fx_conn,
        [ParsedCashReport("U2", "Margin", "USD", 1000)],
        "2026-06-15",
        "test",
    )
    missing_fx_conn.commit()

    missing_fx_data = build_dashboard_data(missing_fx_conn)
    assert missing_fx_data.cash.has_missing_fx is True
    assert missing_fx_data.contributions_total_cad is None
    assert missing_fx_data.account_summaries[0].total_value_cad is None
    assert missing_fx_data.account_summaries[0].simple_return_pct is None
    assert missing_fx_data.simple_return_pct is None


def test_dashboard_simple_return_is_suppressed_when_position_marks_are_incomplete():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction(
                txn_date="2026-06-01",
                broker="CIBC",
                account_external_id="C1",
                account_label="TFSA",
                tax_type="TFSA",
                txn_type="DEPOSIT",
                amount=1000,
                currency="CAD",
                source="test",
                external_id="D4",
            ),
            ParsedTransaction(
                txn_date="2026-06-02",
                broker="CIBC",
                account_external_id="C1",
                account_label="TFSA",
                tax_type="TFSA",
                txn_type="BUY",
                quantity=10,
                price=50,
                amount=-500,
                currency="CAD",
                source="test",
                external_id="B1",
                instrument=ParsedInstrument(
                    "EQUITY", "RY", "ROYAL BANK OF CANADA", "CAD"
                ),
                trade_cost=500,
            ),
        ],
    )
    rebuild_derived_state(conn, "2026-06-15")
    conn.commit()

    data = build_dashboard_data(conn)

    assert data.account_summaries[0].missing_prices == 1
    assert data.account_summaries[0].total_value_cad is None
    assert data.account_summaries[0].simple_return_pct is None
    assert data.simple_return_pct is None


def test_evidence_store_compresses_round_trips_and_dedups_by_hash():
    conn = memory_db()
    xml_text = Path("tests/fixtures/sample_flex.xml").read_text()

    first = store_evidence(
        conn,
        xml_text,
        "manual_login1",
        "manual",
        "2026-07-20",
        "2026-07-21T17:28:53",
        "2026-07-21T18:00:00",
    )
    second = store_evidence(
        conn,
        xml_text,
        "manual_login1",
        "manual",
        "2026-07-20",
        "2026-07-21T17:28:53",
        "2026-07-21T18:01:00",
    )
    rows = list_evidence(conn)

    assert first.was_new is True
    assert second.was_new is False
    assert first.evidence_id == second.evidence_id
    assert first.content_hash == second.content_hash
    assert len(rows) == 1
    assert rows[0]["byte_size"] < rows[0]["raw_size"]
    assert get_evidence(conn, content_hash=first.content_hash) == xml_text


def test_transactions_dedup_lots_positions_and_dashboard_values():
    conn = memory_db()
    transactions = [
        ParsedTransaction(
            txn_date="2026-06-10",
            broker="IBKR",
            account_external_id="U111111",
            account_label="RRSP",
            tax_type="RRSP",
            txn_type="BUY",
            quantity=10,
            price=150,
            amount=-1500,
            currency="USD",
            source="test",
            external_id="T1",
            instrument=ParsedInstrument("EQUITY", "AAPL", "APPLE INC", "USD", "265598"),
            trade_cost=1501,
        ),
        ParsedTransaction(
            txn_date="2026-06-11",
            broker="IBKR",
            account_external_id="U111111",
            account_label="RRSP",
            tax_type="RRSP",
            txn_type="SELL",
            quantity=4,
            price=175,
            amount=700,
            currency="USD",
            source="test",
            external_id="T2",
            instrument=ParsedInstrument("EQUITY", "AAPL", "APPLE INC", "USD", "265598"),
        ),
        ParsedTransaction(
            txn_date="2026-06-09",
            broker="IBKR",
            account_external_id="U111111",
            account_label="RRSP",
            tax_type="RRSP",
            txn_type="DEPOSIT",
            amount=2000,
            currency="USD",
            source="test",
            external_id="C1",
        ),
    ]

    assert append_transactions(conn, transactions) == 3
    assert append_transactions(conn, transactions) == 0
    lots, positions = rebuild_derived_state(conn, "2026-06-15")
    append_fx_rate(conn, "USDCAD", "2026-06-15", 1.35, "test")
    upsert_position_values(
        conn,
        [
            ParsedPositionValue(
                "U111111",
                "RRSP",
                "EQUITY",
                "AAPL",
                "APPLE INC",
                "USD",
                value_native=1200,
                value_base=1620,
                fx_rate_to_base=1.35,
                quantity=6,
                conid="265598",
                mark_price=200,
                fifo_pnl_unrealized=404.19,
            )
        ],
        "2026-06-15",
        "test",
    )
    upsert_cash_balances(conn, [ParsedCashReport("U111111", "RRSP", "USD", 1200)], "2026-06-15", "test")
    conn.commit()

    assert lots == 1
    assert positions == 1
    assert conn.execute("SELECT COUNT(*) AS c FROM transactions").fetchone()["c"] == 3
    assert conn.execute("SELECT remaining_qty FROM lots").fetchone()["remaining_qty"] == 6

    data = build_dashboard_data(conn)

    aapl = next(row for row in data.holdings if row.symbol == "AAPL")
    assert aapl.quantity == 6
    assert aapl.price == 200
    assert aapl.market_value == 1200
    assert aapl.market_value_cad == 1620
    assert round(aapl.cost_basis, 2) == 900.60
    assert round(aapl.avg_cost, 2) == 150.10
    assert round(aapl.unrealized_pnl, 2) == 299.40
    assert aapl.unrealized_pnl_cad == 404.19
    assert aapl.value_source == "IBKR Flex"
    assert all(not row.symbol.startswith("CASH:") for row in data.holdings)
    assert data.cash.accounts[0].usd_cash == 1200
    assert data.cash.accounts[0].net_cash_cad == 1620
    assert data.cash.accounts[0].status == "ok"
    assert data.positions_total_cad == 1620
    assert data.total_cad == 3240
    assert data.contribution_wealth_points[-1].cumulative_contributions_cad == 2700


def test_flex_position_values_round_trip_and_latest_snapshot_wins():
    conn = memory_db()

    values = [
        ParsedPositionValue("U111111", "RRSP", "EQUITY", "AAPL", "APPLE INC", "USD", 1000, 1350, 1.35, 5, "265598")
    ]
    assert upsert_position_values(conn, values, "2026-06-14", "test-old") == 1
    newer = [
        ParsedPositionValue("U111111", "RRSP", "EQUITY", "AAPL", "APPLE INC", "USD", 1200, 1620, 1.35, 6, "265598")
    ]
    assert upsert_position_values(conn, newer, "2026-06-15", "test-new") == 1
    conn.commit()

    rows = latest_position_values(conn)

    assert len(rows) == 1
    assert rows[0]["account_label"] == "RRSP"
    assert rows[0]["symbol"] == "AAPL"
    assert rows[0]["value_native"] == 1200
    assert rows[0]["value_base"] == 1620
    assert rows[0]["quantity"] == 6


def test_dashboard_exposes_account_timestamps_and_mixed_dates():
    conn = memory_db()
    first_evidence = store_evidence(
        conn,
        "<xml>one</xml>",
        "login1",
        "api",
        "2026-09-02",
        "2026-09-03T23:56:00",
        "2026-09-04T04:00:00",
    )
    second_evidence = store_evidence(
        conn,
        "<xml>two</xml>",
        "login2",
        "api",
        "2026-09-01",
        "2026-09-02T01:00:00",
        "2026-09-02T05:00:00",
        pnl_ready=False,
        pnl_message="Realized P/L is not ready and has been disabled for this statement.",
    )
    upsert_position_values(
        conn,
        [ParsedPositionValue("U111111", "Margin", "EQUITY", "AAPL", "APPLE INC", "USD", 100, 135, 1.35, 1, "265598", fifo_pnl_unrealized=10)],
        "2026-09-02",
        "test",
        "2026-09-03T23:56:00",
        "2026-09-04T04:00:00",
        first_evidence.content_hash,
    )
    upsert_position_values(
        conn,
        [ParsedPositionValue("U222222", "RRSP", "EQUITY", "MSFT", "MICROSOFT CORP", "USD", 200, 270, 1.35, 1, "272093")],
        "2026-09-01",
        "test",
        "2026-09-02T01:00:00",
        "2026-09-02T05:00:00",
        second_evidence.content_hash,
    )
    conn.commit()

    data = build_dashboard_data(conn)
    summaries = {summary.account_label: summary for summary in data.account_summaries}
    holdings = {holding.symbol: holding for holding in data.holdings}

    assert data.as_of_date == "2026-09-02"
    assert data.has_mixed_snapshot_dates is True
    assert data.has_pending_cad_pnl is True
    assert summaries["Margin"].snapshot_date == "2026-09-02"
    assert summaries["Margin"].statement_generated_at == "2026-09-03T23:56:00"
    assert summaries["Margin"].ingested_at == "2026-09-04T04:00:00"
    assert summaries["RRSP"].snapshot_date == "2026-09-01"
    assert summaries["RRSP"].cad_pnl_pending == 1
    assert holdings["MSFT"].unrealized_pnl_cad is None
    assert holdings["MSFT"].cad_pnl_status == "pending"


def test_ibkr_flex_value_displays_without_derived_position_and_does_not_double_fx():
    conn = memory_db()
    append_fx_rate(conn, "USDCAD", "2026-06-15", 1.35, "test")
    upsert_position_values(
        conn,
        [ParsedPositionValue("U111111", "RRSP", "EQUITY", "AMZN", "AMAZON.COM INC", "USD", 1224.25, 1724.60, 1.4087, 5, "3691937")],
        "2026-06-15",
        "test",
    )
    conn.commit()

    data = build_dashboard_data(conn)

    amzn = data.holdings[0]
    assert amzn.symbol == "AMZN"
    assert amzn.quantity == 5
    assert amzn.derived_quantity is None
    assert amzn.price == 244.85
    assert amzn.market_value == 1224.25
    assert amzn.market_value_cad == 1724.60
    assert amzn.unrealized_pnl is None
    assert amzn.stale_reason == "missing cost basis"
    assert data.positions_total_cad == 1724.60


def test_cibc_valuation_still_uses_price_and_fx_path():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction(
                txn_date="2026-06-10",
                broker="CIBC",
                account_external_id="TFSA",
                account_label="TFSA",
                tax_type="TFSA",
                txn_type="BUY",
                quantity=10,
                price=100,
                amount=-1000,
                currency="USD",
                source="test",
                external_id="CIBC1",
                instrument=ParsedInstrument("EQUITY", "MSFT", "MICROSOFT CORP", "USD", "272093"),
            )
        ],
    )
    rebuild_derived_state(conn, "2026-06-15")
    instrument_id = conn.execute("SELECT id FROM instruments WHERE symbol = 'MSFT'").fetchone()["id"]
    append_price(conn, instrument_id, "2026-06-15", 120, "USD", "test")
    append_fx_rate(conn, "USDCAD", "2026-06-15", 1.25, "test")
    conn.commit()

    data = build_dashboard_data(conn)

    msft = data.holdings[0]
    assert msft.value_source == "Price"
    assert msft.market_value == 1200
    assert msft.market_value_cad == 1500
    assert msft.unrealized_pnl == 200
    assert msft.unrealized_pnl_cad == 250


def test_price_refresh_selects_only_non_ibkr_positions():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction(
                "2026-06-10",
                "IBKR",
                "U111111",
                "RRSP",
                "RRSP",
                "BUY",
                -100,
                "USD",
                "test",
                "IBKR1",
                ParsedInstrument("EQUITY", "AAPL", "APPLE INC", "USD", "265598"),
                1,
                100,
            ),
            ParsedTransaction(
                "2026-06-10",
                "CIBC",
                "TFSA",
                "TFSA",
                "TFSA",
                "BUY",
                -100,
                "USD",
                "test",
                "CIBC1",
                ParsedInstrument("EQUITY", "MSFT", "MICROSOFT CORP", "USD", "272093"),
                1,
                100,
            ),
        ],
    )
    rebuild_derived_state(conn, "2026-06-15")
    conn.commit()

    rows = instruments_for_price_refresh(conn)

    assert [row["conid"] for row in rows] == ["272093"]


def test_batch_pnl_uses_open_lots_and_latest_marks():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction(
                txn_date="2026-06-10",
                broker="IBKR",
                account_external_id="U111111",
                account_label="RRSP",
                tax_type="RRSP",
                txn_type="BUY",
                quantity=10,
                price=150,
                amount=-1500,
                currency="USD",
                source="test",
                external_id="T1",
                instrument=ParsedInstrument("EQUITY", "AAPL", "APPLE INC", "USD", "265598"),
                trade_cost=1501,
            )
        ],
    )
    rebuild_derived_state(conn, "2026-06-15")
    upsert_position_values(
        conn,
        [
            ParsedPositionValue(
                "U111111",
                "RRSP",
                "EQUITY",
                "AAPL",
                "APPLE INC",
                "USD",
                value_native=2000,
                value_base=2700,
                fx_rate_to_base=1.35,
                quantity=10,
                conid="265598",
                mark_price=200,
            )
        ],
        "2026-06-15",
        "test",
    )
    conn.commit()

    rows = get_batch_pnl(conn)

    assert len(rows) == 1
    assert rows[0].cost_basis == 1501
    assert rows[0].market_value == 2000
    assert round(rows[0].unrealized_pnl, 2) == 499


def test_v3_trade_cost_drives_total_and_batch_usd_pnl_with_flex_cad_pnl():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction(
                txn_date="2026-07-01",
                broker="IBKR",
                account_external_id="U111111",
                account_label="Margin",
                tax_type="UNKNOWN",
                txn_type="BUY",
                quantity=100,
                price=15.9493,
                amount=-1595.9303,
                currency="USD",
                source="test",
                external_id="SOFI1",
                instrument=ParsedInstrument("EQUITY", "SOFI", "SOFI TECHNOLOGIES INC", "USD", "481154823"),
                trade_cost=1595.9303,
                commission=-1.0,
            ),
            ParsedTransaction(
                txn_date="2026-07-02",
                broker="IBKR",
                account_external_id="U111111",
                account_label="Margin",
                tax_type="UNKNOWN",
                txn_type="BUY",
                quantity=20,
                price=16.035,
                amount=-321.70006,
                currency="USD",
                source="test",
                external_id="SOFI2",
                instrument=ParsedInstrument("EQUITY", "SOFI", "SOFI TECHNOLOGIES INC", "USD", "481154823"),
                trade_cost=321.70006,
                commission=-1.00006,
            ),
        ],
    )
    rebuild_derived_state(conn, "2026-08-01")
    upsert_position_values(
        conn,
        [
            ParsedPositionValue(
                "U111111",
                "Margin",
                "EQUITY",
                "SOFI",
                "SOFI TECHNOLOGIES INC",
                "USD",
                value_native=1957.20,
                value_base=2743.41,
                fx_rate_to_base=1.4017,
                quantity=120,
                conid="481154823",
                mark_price=16.31,
                cost_basis_price=22.1113,
                fifo_pnl_unrealized=90.05,
            )
        ],
        "2026-08-01",
        "test",
    )
    conn.commit()

    data = build_dashboard_data(conn)
    sofi = data.holdings[0]
    batches = get_batch_pnl(conn)

    assert round(sofi.avg_cost, 2) == 15.98
    assert round(sofi.cost_basis, 2) == 1917.63
    assert sofi.price == 16.31
    assert round(sofi.market_value, 2) == 1957.20
    assert round(sofi.unrealized_pnl, 2) == 39.57
    assert sofi.market_value_cad == 2743.41
    assert sofi.unrealized_pnl_cad == 90.05
    assert [round(row.cost_per_unit, 2) for row in batches] == [15.96, 16.09]
    assert round(sum(row.cost_basis for row in batches), 2) == round(sofi.cost_basis, 2)
    assert round(sum(row.market_value for row in batches), 2) == round(sofi.market_value, 2)
    assert round(sum(row.unrealized_pnl for row in batches), 2) == round(sofi.unrealized_pnl, 2)


def test_same_day_buys_merge_into_one_weighted_average_batch():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction(
                txn_date="2026-06-11",
                broker="IBKR",
                account_external_id="U111111",
                account_label="RRSP",
                tax_type="RRSP",
                txn_type="BUY",
                quantity=1,
                price=237.56,
                amount=-238.56,
                currency="USD",
                source="test",
                external_id="A1",
                instrument=ParsedInstrument("EQUITY", "AMZN", "AMAZON.COM INC", "USD", "3691937"),
            ),
            ParsedTransaction(
                txn_date="2026-06-11",
                broker="IBKR",
                account_external_id="U111111",
                account_label="RRSP",
                tax_type="RRSP",
                txn_type="BUY",
                quantity=2,
                price=237.49,
                amount=-475.98,
                currency="USD",
                source="test",
                external_id="A2",
                instrument=ParsedInstrument("EQUITY", "AMZN", "AMAZON.COM INC", "USD", "3691937"),
            ),
        ],
    )

    lots, positions = rebuild_derived_state(conn, "2026-06-15")
    lot = conn.execute("SELECT open_quantity, remaining_qty, cost_per_unit FROM lots").fetchone()

    assert lots == 1
    assert positions == 1
    assert lot["open_quantity"] == 3
    assert lot["remaining_qty"] == 3
    assert round(lot["cost_per_unit"], 4) == round((237.56 + 2 * 237.49) / 3, 4)


def test_cibc_csv_transactions_parse_into_canonical_model():
    csv_text = Path("tests/fixtures/cibc_transactions.csv").read_text()

    transactions = parse_cibc_transactions(csv_text)

    assert [txn.txn_type for txn in transactions] == ["DEPOSIT", "BUY", "DIVIDEND"]
    assert transactions[1].broker == "CIBC"
    assert transactions[1].instrument.symbol == "RY"


def test_cash_balance_is_read_from_cash_report_and_net_cash_uses_statement_fx():
    conn = memory_db()
    upsert_cash_balances(conn, [ParsedCashReport("U111111", "RRSP", "USD", -100)], "2026-06-15", "test")
    store_statement_fx(conn, 1.25)
    conn.commit()

    cash = get_cash(conn).accounts[0]

    assert cash.usd_cash == -100
    assert cash.net_cash_cad == -125
    assert cash.status == "ok"


def test_cash_balance_upsert_reads_latest_per_account_currency_and_signed_total():
    conn = memory_db()
    upsert_cash_balances(
        conn,
        [
            ParsedCashReport("U111111", "RRSP", "USD", -100),
            ParsedCashReport("U111111", "RRSP", "CAD", 50),
        ],
        "2026-06-15",
        "test",
    )
    store_statement_fx(conn, 1.25)
    conn.commit()

    cash = get_cash(conn)

    assert len(cash.accounts) == 1
    assert cash.accounts[0].usd_cash == -100
    assert cash.accounts[0].cad_cash == 50
    assert cash.accounts[0].net_cash_cad == -75
    assert cash.accounts[0].status == "ok"
    assert cash.cash_total_cad == -75


def test_cash_net_cash_cad_uses_latest_portfolio_wide_fx_rate():
    conn = memory_db()
    upsert_cash_balances(
        conn,
        [
            ParsedCashReport("U24872141", "Margin", "CAD", 12122.97),
            ParsedCashReport("U24872141", "Margin", "USD", -9657.98),
            ParsedCashReport("U24081754", "RRSP", "CAD", 150.22),
            ParsedCashReport("U24081754", "RRSP", "USD", 198.86),
        ],
        "2026-08-01",
        "test",
    )
    store_statement_fx(conn, 1.25, "2026-07-31")
    store_statement_fx(conn, 1.4017, "2026-08-01", value_base=67185.21)
    conn.commit()

    data = build_dashboard_data(conn)
    cash_by_account = {row.account_label: row for row in data.cash.accounts}

    assert round(cash_by_account["Margin"].net_cash_cad, 2) == -1414.62
    assert round(cash_by_account["RRSP"].net_cash_cad, 2) == 428.96
    assert round(data.cash.cash_total_cad, 2) == -985.66
    assert round(data.total_cad, 2) == 66199.55


def test_cash_fx_uses_latest_usd_position_value_not_cad_position_value():
    conn = memory_db()
    upsert_cash_balances(
        conn,
        [ParsedCashReport("U111111", "RRSP", "USD", -100)],
        "2026-06-15",
        "test",
    )
    upsert_position_values(
        conn,
        [
            ParsedPositionValue("U111111", "RRSP", "EQUITY", "AAPL", "APPLE INC", "USD", 100, 140, 1.4, 1, "265598"),
            ParsedPositionValue("U111111", "RRSP", "ETF", "XIC", "ISHARES CORE S&P TSX CAPPED COMP", "CAD", 32, 32, 1, 1, "756733"),
        ],
        "2026-06-15",
        "test",
    )
    conn.commit()

    cash = get_cash(conn)

    assert cash.accounts[0].net_cash_cad == -140


def test_cash_with_usd_balance_needs_fx_when_no_position_values_exist():
    conn = memory_db()
    upsert_cash_balances(conn, [ParsedCashReport("U111111", "RRSP", "USD", 100)], "2026-06-15", "test")
    conn.commit()

    cash = get_cash(conn)

    assert cash.accounts[0].net_cash_cad is None
    assert cash.accounts[0].status == "needs FX"
    assert cash.cash_total_cad == 0
    assert cash.has_missing_fx is True


def test_cash_with_zero_usd_does_not_need_fx():
    conn = memory_db()
    upsert_cash_balances(
        conn,
        [
            ParsedCashReport("U111111", "RRSP", "CAD", 250),
            ParsedCashReport("U111111", "RRSP", "USD", 0),
        ],
        "2026-06-15",
        "test",
    )
    conn.commit()

    cash = get_cash(conn)

    assert cash.accounts[0].net_cash_cad == 250
    assert cash.accounts[0].status == "ok"
    assert cash.cash_total_cad == 250


def test_contributions_series_nets_offsetting_pairs_and_total_is_signed():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction("2026-05-01", "IBKR", "U111111", "RRSP", "RRSP", "DEPOSIT", 763.69, "CAD", "test", "C1"),
            ParsedTransaction("2026-05-01", "IBKR", "U111111", "RRSP", "RRSP", "WITHDRAWAL", -763.69, "CAD", "test", "C2"),
            ParsedTransaction("2026-05-02", "IBKR", "U111111", "RRSP", "RRSP", "DEPOSIT", 28500, "CAD", "test", "C3"),
        ],
    )
    conn.commit()

    data = build_dashboard_data(conn)

    assert data.contribution_wealth_points[0].date == "2026-05-01"
    assert data.contribution_wealth_points[0].cumulative_contributions_cad == 0
    assert data.contribution_wealth_points[-1].cumulative_contributions_cad == 28500
    assert data.contributions_total_cad == 28500


def test_contribution_wealth_series_groups_effective_dates_and_uses_nearest_nav():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction(
                "2026-01-27", "IBKR", "U1", "Account 1", "UNKNOWN",
                "DEPOSIT", 5000, "CAD", "test", "C1",
                available_date="2026-02-02", report_date="2026-02-02",
                settle_date="2026-01-27",
            ),
            ParsedTransaction(
                "2026-01-29", "IBKR", "U2", "Account 2", "UNKNOWN",
                "DEPOSIT", 2500, "CAD", "test", "C2",
                report_date="2026-02-02", settle_date="2026-01-29",
            ),
            ParsedTransaction(
                "2026-02-01", "IBKR", "U1", "Account 1", "UNKNOWN",
                "DEPOSIT", 1000, "CAD", "test", "C3",
                settle_date="2026-02-04",
            ),
            ParsedTransaction(
                "2026-02-07", "IBKR", "U2", "Account 2", "UNKNOWN",
                "DEPOSIT", 500, "CAD", "test", "C4",
            ),
        ],
    )
    upsert_daily_nav(
        conn,
        [
            ParsedDailyNav("U1", "Account 1", "2026-02-02", "CAD", 6000),
            ParsedDailyNav("U2", "Account 2", "2026-02-02", "CAD", 3000),
            ParsedDailyNav("U1", "Account 1", "2026-02-06", "CAD", 7000),
            ParsedDailyNav("U2", "Account 2", "2026-02-06", "CAD", 3500),
            ParsedDailyNav("U1", "Account 1", "2026-02-07", "CAD", 7100),
            ParsedDailyNav("U2", "Account 2", "2026-02-07", "CAD", 3600),
        ],
    )
    conn.commit()

    points = get_contribution_wealth_series(conn)

    assert [point.date for point in points] == [
        "2026-02-02", "2026-02-04", "2026-02-07"
    ]
    assert points[0].cumulative_contributions_cad == 7500
    assert points[0].total_value_cad == 9000
    assert points[0].change_in_value_cad == 1500
    assert points[0].growth_pct == 20
    assert points[1].cumulative_contributions_cad == 8500
    assert points[1].total_value_cad == 10500
    assert round(points[1].growth_pct, 6) == round((2000 / 8500) * 100, 6)
    assert points[2].cumulative_contributions_cad == 9000
    assert points[2].total_value_cad == 10700


def test_contribution_wealth_series_is_zero_safe_and_rejects_distant_nav():
    conn = memory_db()
    append_transactions(
        conn,
        [
            ParsedTransaction(
                "2026-02-02", "IBKR", "U1", "Account 1", "UNKNOWN",
                "DEPOSIT", 100, "CAD", "test", "C1",
                available_date="2026-02-02",
            ),
            ParsedTransaction(
                "2026-02-02", "IBKR", "U1", "Account 1", "UNKNOWN",
                "WITHDRAWAL", -100, "CAD", "test", "C2",
                available_date="2026-02-02",
            ),
            ParsedTransaction(
                "2026-03-01", "IBKR", "U1", "Account 1", "UNKNOWN",
                "DEPOSIT", 1000, "CAD", "test", "C3",
                available_date="2026-03-01",
            ),
        ],
    )
    upsert_daily_nav(
        conn,
        [ParsedDailyNav("U1", "Account 1", "2026-02-02", "CAD", 100)],
    )
    conn.commit()

    points = get_contribution_wealth_series(conn)

    assert points[0].cumulative_contributions_cad == 0
    assert points[0].total_value_cad == 100
    assert points[0].change_in_value_cad == 100
    assert points[0].growth_pct is None
    assert points[1].total_value_cad is None
    assert points[1].change_in_value_cad is None
    assert points[1].growth_pct is None


def test_schema_10_migration_preserves_transactions_and_adds_alignment_dates():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            txn_date TEXT NOT NULL,
            account_id INTEGER NOT NULL,
            instrument_id INTEGER,
            txn_type TEXT NOT NULL,
            quantity REAL,
            price REAL,
            trade_cost REAL,
            commission REAL,
            amount REAL NOT NULL,
            currency TEXT NOT NULL,
            source TEXT NOT NULL,
            external_id TEXT,
            content_hash TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX idx_transactions_external_id
        ON transactions(source, external_id)
        WHERE external_id IS NOT NULL AND external_id != "";
        INSERT INTO transactions
            (txn_date, account_id, txn_type, amount, currency, source, external_id)
        VALUES ("2026-01-27", 1, "DEPOSIT", 5000, "CAD", "legacy", "C1");
        PRAGMA user_version = 10;
        """
    )

    init_db(conn)

    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(transactions)")
    }
    row = conn.execute(
        "SELECT external_id, report_date, available_date, settle_date FROM transactions"
    ).fetchone()

    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert {"report_date", "available_date", "settle_date"} <= columns
    assert row["external_id"] == "C1"
    assert row["report_date"] is None
    assert row["available_date"] is None
    assert row["settle_date"] is None


def _ingest_twr_fixture(conn, filename, source):
    xml_text = Path(filename).read_text()
    transactions = parse_flex_transactions(xml_text, source=source)
    summaries = parse_flex_change_in_nav(xml_text)
    daily = parse_flex_daily_nav(xml_text)
    append_transactions(conn, transactions)
    upsert_nav_summary(conn, summaries, source)
    upsert_daily_nav(conn, daily, source)
    conn.commit()
    account_id = conn.execute(
        "SELECT id FROM accounts WHERE external_id = ?",
        (summaries[0].account_external_id,),
    ).fetchone()["id"]
    return summaries[0], account_id


def test_duplicate_transaction_ingest_enriches_alignment_dates():
    conn = memory_db()
    original = ParsedTransaction(
        txn_date="2026-01-27",
        broker="IBKR",
        account_external_id="U1",
        account_label="RRSP",
        tax_type="RRSP",
        txn_type="DEPOSIT",
        amount=5000,
        currency="CAD",
        source="ibkr_flex_login1",
        external_id="C1",
    )
    enriched = ParsedTransaction(
        txn_date="2026-01-27",
        broker="IBKR",
        account_external_id="U1",
        account_label="RRSP",
        tax_type="RRSP",
        txn_type="DEPOSIT",
        amount=5000,
        currency="CAD",
        source="ibkr_flex_login1",
        external_id="C1",
        report_date="2026-02-02",
        available_date="2026-02-02",
        settle_date="2026-01-27",
    )

    assert append_transactions(conn, [original]) == 1
    assert append_transactions(conn, [enriched]) == 0
    row = conn.execute(
        "SELECT report_date, available_date, settle_date FROM transactions WHERE external_id = ?",
        ("C1",),
    ).fetchone()

    assert row["report_date"] == "2026-02-02"
    assert row["available_date"] == "2026-02-02"
    assert row["settle_date"] == "2026-01-27"


def test_twr_alignment_matches_broker_fixtures_and_keeps_contribution_dates():
    conn = memory_db()
    fixtures = [
        (
            "docs/phase-2-dev-notes-and-specs/rrsp_v1_phase2.31.xml",
            "rrsp_phase231",
        ),
        (
            "docs/phase-2-dev-notes-and-specs/testing_v3_phase2.31.xml",
            "corporate_phase231",
        ),
    ]
    summaries = []

    for filename, source in fixtures:
        summary, account_id = _ingest_twr_fixture(conn, filename, source)
        summaries.append(summary)
        nav = [
            (row["report_date"], row["nav"])
            for row in daily_nav_series(conn, account_id)
        ]
        aligned_flows = [
            (row["flow_date"], row["amount_cad"])
            for row in contribution_cashflows_cad(conn, account_id)
        ]
        computed = compute_twr(nav, aligned_flows)
        ledger_flows = [
            (row["txn_date"], row["amount"])
            for row in conn.execute(
                """
                SELECT txn_date, SUM(amount) AS amount
                FROM transactions
                WHERE account_id = ?
                  AND txn_type IN ("DEPOSIT", "WITHDRAWAL")
                GROUP BY txn_date
                ORDER BY txn_date
                """,
                (account_id,),
            ).fetchall()
        ]
        misaligned = compute_twr(nav, ledger_flows)

        assert computed is not None
        assert abs(computed - summary.twr) <= 0.75
        assert misaligned is not None
        assert abs(misaligned - summary.twr) > 100

    rrsp_account_id = conn.execute(
        "SELECT id FROM accounts WHERE external_id = ?",
        ("U24081754",),
    ).fetchone()["id"]
    rrsp_ledger_dates = [
        row["txn_date"]
        for row in conn.execute(
            """
            SELECT txn_date, currency, SUM(amount) AS amount
            FROM transactions
            WHERE account_id = ? AND txn_type IN ("DEPOSIT", "WITHDRAWAL")
            GROUP BY txn_date, currency
            ORDER BY txn_date
            """,
            (rrsp_account_id,),
        ).fetchall()
    ]
    assert rrsp_ledger_dates == ["2026-01-27", "2026-01-29"]

    consolidated = get_consolidated_twr(conn)
    total_ending_nav = sum(summary.ending_value for summary in summaries)
    naive_weighted = sum(
        summary.twr * summary.ending_value for summary in summaries
    ) / total_ending_nav

    assert consolidated is not None
    assert abs(consolidated - naive_weighted) > 0.01


def test_reference_data_columns_can_be_updated():
    conn = memory_db()
    instrument_id = upsert_instrument(
        conn,
        ParsedInstrument("EQUITY", "AAPL", "APPLE INC", "USD", "265598"),
    )
    columns = conn.execute("SELECT sector, attributes FROM instruments WHERE id = ?", (instrument_id,)).fetchone()
    assert columns["sector"] is None
    assert columns["attributes"] is None
