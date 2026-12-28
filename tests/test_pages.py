import json
import re
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import ParsedPositionValue
from app.repository.db import connect, init_db
from app.repository.position_values import upsert_position_values


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = str(tmp_path / "portfolio.sqlite3")
    monkeypatch.setenv("DATABASE_PATH", path)
    monkeypatch.setenv("MANUAL_USDCAD_RATE", "")
    with closing(connect(path)) as conn:
        init_db(conn)
        with conn:
            upsert_position_values(conn, [
                ParsedPositionValue(
                    "U1", "RRSP", "EQUITY", "TEST", "Example </script> & Co", "USD",
                    10, 13.456789, 1.3456789, 1, None,
                ),
            ], "2026-12-24", "test")
    with TestClient(app, base_url="http://127.0.0.1") as http:
        yield http


def test_shared_navigation_and_embedded_dashboard(client):
    expected = client.get("/api/dashboard").json()
    pages = {
        "/": ("Ledger", ["Consolidated Holdings", "Account Drilldown"]),
        "/overview": ("Overview", ["Balance Trend", "Contributions", "Cash vs. Stock", "Return"]),
        "/analyst": ("Portfolio Analyst", ["Weight by Value", "Weight by Cost", "Return by Holding"]),
    }
    for path, (label, headings) in pages.items():
        response = client.get(path)
        assert response.status_code == 200
        html = response.text
        assert html.count('aria-current="page"') == 1
        assert f'<a href="{path}" aria-current="page">{label}</a>' in html
        assert all(f'href="{url}"' in html for url in pages)
        assert all(f"<h2>{heading}</h2>" in html for heading in headings)
        assert f"Latest snapshot: {expected['as_of_date']}" in html
        assert '/static/css/app.css' in html
        if path == "/":
            assert "<table>" in html
            continue
        assert html.count("</script>") == 1
        embedded = re.search(r'<script id="page-data" type="application/json">(.*?)</script>', html, re.S)
        assert embedded and json.loads(embedded.group(1)) == expected
        assert "fetch(" not in html


def test_landing_bookmark_redirects_to_overview(client):
    response = client.get("/landing")
    assert response.history[0].status_code == 307
    assert response.url.path == "/overview"
    assert "<h1>Overview</h1>" in response.text


def test_static_styles_and_ledger_redirect(client):
    for name in ("tokens", "app"):
        response = client.get(f"/static/css/{name}.css")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/css")
    response = client.post("/upload/cibc-holdings", files={"file": ("invalid.csv", b"invalid")})
    assert response.history[0].status_code == 303
    assert response.url.path == "/"
    assert "cibc_holdings: failed" in response.text
