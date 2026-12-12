from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest
import yfinance

from app.config import FlexLoginConfig, Settings
from app.db import connect, init_db, transaction
from app.ingestion.cibc_csv import parse_cibc_holdings
from app.ingestion.market_data import fetch_eod, yahoo_listing
from app.models import MarketDataBar, ParsedPositionValue
from app.repository import market_data as repo
from app.repository.position_values import CIBC_HOLDINGS_SOURCE, replace_cibc_holdings, upsert_position_values
from app.routes import dashboard
from app.services import market_data
from app.services.valuation import build_dashboard_data


@pytest.fixture
def conn():
    connection = connect(":memory:")
    init_db(connection)
    yield connection
    connection.close()


def seed_cibc(conn, *, day=20, symbols=("SOFI",)):
    fixture = Path(__file__).with_name("fixtures") / "cibc_holdings.csv"
    snapshot = parse_cibc_holdings(fixture.read_text().replace("November 20", f"November {day}"))
    snapshot = replace(snapshot, positions=[row for row in snapshot.positions if row.symbol in symbols])
    with transaction(conn):
        replace_cibc_holdings(conn, snapshot, f"2026-11-{day}T15:00:00")


def test_market_data_adapter_keeps_raw_and_adjusted_closes(monkeypatch):
    class FakeTicker:
        def __init__(self, ticker):
            assert ticker == "SHOP.TO"

        def history(self, **kwargs):
            assert kwargs["start"] == "2026-11-20"
            assert kwargs["end"] == "2026-11-25"
            assert kwargs["auto_adjust"] is False
            assert kwargs["actions"] is True
            return pd.DataFrame(
                {"Close": [50, float("nan"), 51], "Adj Close": [49, 49, 50], "Stock Splits": [2, 0, 0]},
                index=pd.to_datetime(["2026-11-20", "2026-11-24", "2026-11-25"]),
            )

        def get_history_metadata(self):
            return {"currency": "CAD"}

    monkeypatch.setattr(yfinance, "Ticker", FakeTicker)
    assert yahoo_listing("SHOP", "CAD", "TSX").ticker == "SHOP.TO"
    assert yahoo_listing("BRK B", "USD", "NYSE").ticker == "BRK-B"
    assert yahoo_listing("SHOP", "CAD", None) is None
    assert fetch_eod(8, "SHOP.TO", "2026-11-20", "2026-11-24") == [
        MarketDataBar(8, "SHOP.TO", "2026-11-20", "CAD", 50, adjusted_close=49, split_ratio=2),
    ]


def test_refresh_all_waits_for_shared_flex_close_then_reprices(monkeypatch, conn):
    seed_cibc(conn)
    settings = Settings(
        ":memory:", "", "", {
            "login1": FlexLoginConfig("login1", "", "one"),
            "login2": FlexLoginConfig("login2", "", "two"),
        },
        None, flex_inter_login_delay_seconds=0, flex_refresh_cooldown_seconds=0,
    )
    closes = {"one": "20261124", "two": "20261123"}
    events = []

    class FakeFlex:
        def __init__(self, _):
            pass

        def fetch_statement(self, _, query_id):
            events.append(query_id)
            position = """
                <OpenPosition accountId="U1" symbol="SOFI" assetCategory="STK"
                    currency="USD" listingExchange="NASDAQ" position="10"
                    positionValue="190" positionValueInBase="247" fxRateToBase="1.3"
                    fifoPnlUnrealized="65"/>
            """ if query_id == "one" else ""
            return f'<FlexQueryResponse><FlexStatement toDate="{closes[query_id]}">{position}</FlexStatement></FlexQueryResponse>'

    def bars(instrument_id, ticker, start, end):
        events.append("yahoo")
        assert not conn.in_transaction
        assert end == "2026-11-24"
        assert start == "2026-11-17"
        return [
            MarketDataBar(instrument_id, ticker, date, "USD", 20)
            for date in market_data._sessions("XNYS", start, end)
        ]

    monkeypatch.setattr(dashboard, "FlexClient", FakeFlex)
    monkeypatch.setattr(market_data, "fetch_eod", bars)
    dashboard.refresh_transactions(settings, conn)
    assert events == ["one", "two"]
    before = build_dashboard_data(conn)
    assert "login2: 2026-11-23" in before.market_data_message
    assert next(row for row in before.holdings if row.account_broker == "CIBC").price == 15

    closes["two"] = "20261124"
    dashboard.refresh_transactions(settings, conn)
    assert events == ["one", "two", "one", "two", "yahoo"]
    after = build_dashboard_data(conn)
    cibc = next(row for row in after.holdings if row.account_broker == "CIBC")
    assert (cibc.price, cibc.quantity, cibc.cost_basis, cibc.unrealized_pnl) == (20, 4, 40, 40)
    assert cibc.market_value_cad == 104
    assert cibc.unrealized_pnl_cad == 52
    assert cibc.market_fx_source == "IBKR Flex"
    assert cibc.market_bar_date == "2026-11-24"
    assert after.consolidated[0].price == 19
    assert after.consolidated[0].market_value == 270
    assert after.consolidated[0].unrealized_pnl_cad == 117
    assert after.price_checks[0].diff_pct == -5
    html = dashboard.templates.get_template("dashboard.html").render(data=after)
    assert "IBKR Price Checks" in html and "CIBC Yahoo EOD" in html
    assert "/refresh/prices" not in html
    assert "/refresh/market-data" in html

    closes["two"] = "20261123"
    dashboard.refresh_transactions(settings, conn)
    assert events[-2:] == ["one", "two"]
    assert build_dashboard_data(conn).holdings[0].market_bar_date == "2026-11-24"

    seed_cibc(conn, day=25, symbols=("AMD",))
    reseeded = build_dashboard_data(conn)
    assert [row.symbol for row in reseeded.holdings if row.account_broker == "CIBC"] == ["AMD"]
    assert conn.execute("SELECT count(*) FROM cibc_market_marks").fetchone()[0] == 0


def test_market_refresh_retries_instrument_gap_and_preserves_marks(monkeypatch, conn):
    seed_cibc(conn, symbols=("AMD", "SOFI"))
    repo.record_flex_close(conn, "login1", "2026-11-24")
    conn.commit()
    fail = True
    fetched = []

    def bars(instrument_id, ticker, start, end):
        fetched.append((ticker, start, end))
        if fail and ticker == "SOFI":
            raise RuntimeError("Yahoo unavailable")
        return [
            MarketDataBar(instrument_id, ticker, date, "USD", 20)
            for date in market_data._sessions("XNYS", start, end)
        ]

    monkeypatch.setattr(market_data, "fetch_eod", bars)

    def refresh():
        market_data.refresh_market_data(conn, ["login1"], build_dashboard_data(conn).holdings)
        return build_dashboard_data(conn)

    first = refresh()
    assert "partial_success" in first.market_data_message
    assert [(row.symbol, row.price) for row in first.holdings] == [("AMD", 20), ("SOFI", 15)]
    assert first.holdings[0].market_fx_source == "CIBC CSV"
    assert first.holdings[0].unrealized_pnl_cad is None
    fail = False
    repo.record_flex_close(conn, "login1", "2026-12-10")
    conn.commit()
    second = refresh()
    assert ("AMD", "2026-11-25", "2026-12-10") in fetched
    assert ("SOFI", "2026-11-17", "2026-12-10") in fetched
    assert [row.market_bar_date for row in second.holdings] == ["2026-12-10", "2026-12-10"]
    assert second.market_data_message.startswith("market_data: success")
    assert refresh().market_data_message.endswith("Stored 0 new bars for 2 listings. Updated 2 CIBC marks; held 0.")


def test_holiday_fallback_and_split_keep_actual_mark_dates(monkeypatch, conn):
    seed_cibc(conn)
    repo.record_flex_close(conn, "login1", "2026-11-26")  # US Thanksgiving
    conn.commit()

    def bars(instrument_id, ticker, start, end):
        return [
            MarketDataBar(instrument_id, ticker, date, "USD", 20,
                          split_ratio=2 if date == "2026-11-27" else None)
            for date in market_data._sessions("XNYS", start, end)
        ]

    monkeypatch.setattr(market_data, "fetch_eod", bars)
    market_data.refresh_market_data(conn, ["login1"], build_dashboard_data(conn).holdings)
    assert build_dashboard_data(conn).holdings[0].market_bar_date == "2026-11-25"
    repo.record_flex_close(conn, "login1", "2026-11-27")
    conn.commit()
    market_data.refresh_market_data(conn, ["login1"], build_dashboard_data(conn).holdings)
    row = build_dashboard_data(conn).holdings[0]
    assert row.market_bar_date == "2026-11-25"
    assert "Split since CSV" in row.stale_reason


def test_combined_cad_pnl_uses_two_flex_values_and_fx_from_the_cibc_price_date(conn):
    seed_cibc(conn)
    price_date = "2026-11-24"
    for account, pnl in (("U1", 65), ("U2", -15)):
        upsert_position_values(
            conn, [ParsedPositionValue(account, account, "EQUITY", "SOFI", "SOFI", "USD",
                                       100, 130, 1.3, 5, None, fifo_pnl_unrealized=pnl)],
            price_date, "test",
        )
    upsert_position_values(
        conn, [ParsedPositionValue("U3", "U3", "EQUITY", "AAPL", "AAPL", "USD",
                                   100, 150, 1.5, 1, None, fifo_pnl_unrealized=10)],
        "2026-11-26", "test",
    )
    seed = repo.cibc_seed_rows(conn, CIBC_HOLDINGS_SOURCE)[0]
    repo.accept_cibc_mark(
        conn, seed["id"], "2026-11-26", {"date": price_date, "close": 8}, 1.5, "IBKR Flex",
    )
    conn.commit()

    data = build_dashboard_data(conn)
    cibc = next(row for row in data.holdings if row.account_broker == "CIBC")
    sofi = next(row for row in data.consolidated if row.symbol == "SOFI")
    assert cibc.unrealized_pnl == -8
    assert cibc.unrealized_pnl_cad == pytest.approx(-10.4)
    assert sofi.unrealized_pnl_cad == pytest.approx(65 - 15 - 10.4)
    html = dashboard.templates.get_template("dashboard.html").render(data=data)
    assert 'class="num loss">$-10.40</td>' in html
    assert 'class="num profit">$39.60</td>' in html


def test_v13_migration_preserves_cibc_seed_and_recovers_flex_close(conn):
    from app.repository.evidence import store_evidence

    seed_cibc(conn)
    store_evidence(conn, "<FlexQueryResponse/>", "login1", "api", "2026-11-24", None, "2026-11-25")
    conn.execute("DROP TABLE flex_statement_closes")
    conn.execute("ALTER TABLE instruments DROP COLUMN listing_exchange")
    conn.execute("PRAGMA user_version = 13")
    conn.commit()

    init_db(conn)

    assert market_data.shared_flex_close(conn, ["login1"]) == "2026-11-24"
    assert build_dashboard_data(conn).holdings[0].cost_basis == 40


@pytest.mark.parametrize(
    "second_price, second_date, expected_status",
    [
        (100.009, "2026-11-24", None),
        (100.01, "2026-11-24", "different account marks"),
        (100.02, "2026-11-24", "different account marks"),
        (100.0, "2026-11-25", "mixed mark dates"),
    ],
)
def test_consolidated_mark_warning_uses_one_cent_threshold(conn, second_price, second_date, expected_status):
    for account, price, date in (("U1", 100.0, "2026-11-24"), ("U2", second_price, second_date)):
        upsert_position_values(
            conn, [ParsedPositionValue(
                account, account, "EQUITY", "SOFI", "SOFI", "USD",
                price, price * 1.3, 1.3, 1, None, mark_price=price,
            )], date, "test",
        )

    assert build_dashboard_data(conn).consolidated[0].stale_reason == expected_status
