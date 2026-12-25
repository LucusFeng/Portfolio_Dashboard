import sqlite3
from contextlib import closing
from dataclasses import asdict

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app
from app.models import ParsedCashReport, ParsedInstrument, ParsedPosition, ParsedPositionValue, ParsedTransaction
from app.repository.cash import upsert_cash_balances
from app.repository.db import SCHEMA_VERSION, connect, init_db, read_snapshot
from app.repository.evidence import store_evidence
from app.repository.position_values import upsert_position_values
from app.repository.positions import rebuild_derived_state, record_reconciliation
from app.repository.runs import record_run
from app.repository.transactions import append_transactions
from app.services.valuation import build_dashboard_data


@pytest.fixture
def api_db(tmp_path, monkeypatch):
    path = tmp_path / "portfolio #1.sqlite3"
    settings = Settings(str(path), "", "", {}, None)
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.routes.api.get_settings", lambda: settings)
    monkeypatch.setattr("app.routes.dashboard.get_settings", lambda: settings)
    with closing(connect(str(path))) as conn:
        init_db(conn)
        yield path, conn


def seed_dashboard(conn):
    append_transactions(conn, [
        ParsedTransaction(
            "2026-12-08", "IBKR", "U1", "RRSP", "RRSP", "BUY", -100.0, "CAD", "test",
            instrument=ParsedInstrument("EQUITY", "TEST", "Test Corporation", "CAD"),
            quantity=2, price=50.0,
        ),
        ParsedTransaction(
            "2026-12-08", "IBKR", "U1", "RRSP", "RRSP", "DEPOSIT", 100.0, "CAD", "test",
        ),
    ])
    rebuild_derived_state(conn, "2026-12-11")
    evidence = store_evidence(
        conn, "<FlexStatement/>", "login1", "api", "2026-12-11", None,
        "2026-12-12T01:00:00", pnl_ready=False,
    )
    upsert_position_values(conn, [
        ParsedPositionValue(
            "U1", "RRSP", "EQUITY", "TEST", "Test Corporation", "CAD",
            123.456789123, 123.456789123, 1.0, 2, None, mark_price=61.7283945615,
        ),
    ], "2026-12-11", "test", content_hash=evidence.content_hash)
    upsert_position_values(conn, [
        ParsedPositionValue(
            "U2", "Margin", "EQUITY", "OTHER", "Other Corporation", "CAD",
            100.0, 100.0, 1.0, 1, None, mark_price=100.0, fifo_pnl_unrealized=0.0,
        ),
    ], "2026-12-10", "test")
    record_reconciliation(conn, [
        ParsedPosition("U1", "RRSP", "EQUITY", "TEST", "Test Corporation", "CAD", 3, None, None),
    ], "2026-12-11", "test")
    upsert_cash_balances(conn, [ParsedCashReport("U1", "RRSP", "USD", 12.50)], "2026-12-11", "test")
    record_run(conn, "transactions", "success", "Flex fixture loaded.")
    record_run(conn, "market_data", "skipped", "Market data fixture.")
    conn.commit()


def test_dashboard_http_matches_service_and_existing_page(api_db):
    _, conn = api_db
    seed_dashboard(conn)
    expected = asdict(build_dashboard_data(conn))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.get("/api/dashboard")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        data = response.json()
        assert data == expected
        assert data["has_mixed_snapshot_dates"] is True
        assert data["has_pending_cad_pnl"] is True
        assert data["cash"]["has_missing_fx"] is True
        assert data["cash"]["accounts"][0]["net_cash_cad"] is None
        assert data["reconciliation_warnings"][0]["symbol"] == "TEST"
        assert data["contribution_wealth_points"][0]["cumulative_contributions_cad"] == 100.0
        holdings = {row["symbol"]: row for row in data["holdings"]}
        assert holdings["TEST"]["unrealized_pnl_cad"] is None
        assert holdings["OTHER"]["unrealized_pnl_cad"] == 0.0
        assert holdings["TEST"]["market_value_cad"] == 123.456789123
        for holding in data["holdings"] + data["consolidated"]:
            assert type(holding["instrument_id"]) is int

        page = client.get("/")
        assert page.status_code == 200
        assert f'${data["total_cad"]:.2f}' in page.text
        assert client.get("/health").status_code == 200


def test_meta_matches_dashboard_without_building_full_payload(api_db, monkeypatch):
    _, conn = api_db
    seed_dashboard(conn)
    expected = asdict(build_dashboard_data(conn))
    fields = {
        "as_of_date", "has_mixed_snapshot_dates", "has_pending_cad_pnl",
        "last_ingestion_message", "market_data_message",
    }

    def fail(*args, **kwargs):
        pytest.fail("Metadata loaded a full-dashboard calculation")

    for name in ("get_portfolio", "get_batch_pnl", "get_contribution_wealth_series", "get_consolidated_twr"):
        monkeypatch.setattr(f"app.services.valuation.{name}", fail)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.get("/api/meta")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        **{key: expected[key] for key in fields},
        "schema_version": SCHEMA_VERSION,
    }


def test_api_reads_are_local_and_do_not_write(api_db):
    path, _ = api_db
    with TestClient(app, base_url="http://127.0.0.1") as client:
        before = path.read_bytes()
        assert client.get("/api/dashboard").json()["as_of_date"] is None
        assert client.get("/api/meta").json()["as_of_date"] is None
        assert client.post("/api/dashboard").status_code == 405
        assert client.post("/api/meta").status_code == 405
        assert client.get("/api/dashboard", headers={"Host": "external.example"}).status_code == 400
        assert path.read_bytes() == before

    with read_snapshot(str(path)) as conn, pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("CREATE TABLE write_attempt (id INTEGER)")
