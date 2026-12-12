from dataclasses import replace
from pathlib import Path

from app.db import connect, init_db, transaction
from app.ingestion.cibc_csv import parse_cibc_holdings
from app.repository.evidence import store_evidence
from app.repository.position_values import replace_cibc_holdings
from app.routes.dashboard import _ingest_flex_xml, templates
from app.services.valuation import build_dashboard_data


def _statement(day, symbols=(), *, account="UTEST", generated="200000", include_positions=True):
    rows = "".join(
        f'<OpenPosition symbol="{symbol}" description="{symbol} INC" '
        'assetCategory="STK" currency="USD" '
        'position="2" positionValue="40" positionValueInBase="56" markPrice="20" fxRateToBase="1.4"/>'
        for symbol in symbols
    )
    section = f"<OpenPositions>{rows}</OpenPositions>" if include_positions else rows
    return (
        f'<FlexStatement accountId="{account}" toDate="202612{day}" '
        f'whenGenerated="202612{day};{generated}">{section}</FlexStatement>'
    )


def _ingest(conn, xml):
    with transaction(conn):
        _ingest_flex_xml(conn, xml, "login1")


def test_latest_flex_holdings_remove_exits_but_keep_a_cibc_position():
    with connect(":memory:") as conn:
        init_db(conn)
        csv = (Path(__file__).parent / "fixtures" / "cibc_holdings.csv").read_text()
        seed = parse_cibc_holdings(csv)
        seed = replace(seed, positions=[replace(seed.positions[0], symbol="NVDA", name="NVIDIA")])
        replace_cibc_holdings(conn, seed, "2026-12-04")
        _ingest(conn, _statement("09", ("CRM", "DRAM", "NFLX", "NVDA", "AMZN")))
        _ingest(conn, _statement("09", ("GOOG",), account="UOTHER"))
        _ingest(conn, _statement("10", ("AMZN",)))
        _ingest(conn, _statement("10", ("AMZN",), generated="130000").replace('markPrice="20"', 'markPrice="11"'))
        _ingest(conn, _statement("11", ("CRM", "AMZN"), include_positions=False))
        _ingest(conn, _statement("09", ("CRM", "DRAM", "NFLX", "NVDA")))

        data = build_dashboard_data(conn)
        assert sorted((row.symbol, row.account_broker, row.price) for row in data.holdings) == [
            ("AMZN", "IBKR", 20), ("GOOG", "IBKR", 20), ("NVDA", "CIBC", seed.positions[0].mark_price),
        ]
        assert [row.symbol for row in data.consolidated] == ["AMZN", "GOOG", "NVDA"]
        assert conn.execute("SELECT count(*) FROM position_values").fetchone()[0] == 10
        html = templates.get_template("dashboard.html").render(data=data)
        assert all(f"<td>{symbol}</td>" not in html for symbol in ("CRM", "DRAM", "NFLX"))
        assert html.count("<td>NVDA</td>") == 2

        _ingest(conn, _statement("11"))
        assert {row.symbol for row in build_dashboard_data(conn).holdings} == {"GOOG", "NVDA"}


def test_v14_upgrade_restores_current_holdings_from_saved_evidence():
    with connect(":memory:") as conn:
        init_db(conn)
        _ingest(conn, _statement("09", ("CRM", "AMZN")))
        _ingest(conn, _statement("10", ("AMZN",)))
        store_evidence(conn, _statement("11", include_positions=False), "login1", "api",
                       "2026-12-11", None, "2026-12-12")
        conn.execute("DROP TABLE flex_open_position_members")
        conn.execute("DROP TABLE flex_open_position_snapshots")
        conn.execute("PRAGMA user_version = 14")
        conn.commit()

        init_db(conn)

        assert [row.symbol for row in build_dashboard_data(conn).holdings] == ["AMZN"]
        assert conn.execute("SELECT count(*) FROM position_values").fetchone()[0] == 3
        assert conn.execute("SELECT count(*) FROM evidence_store").fetchone()[0] == 3
