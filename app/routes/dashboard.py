import time
import datetime as dt
from dataclasses import replace

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import Settings, get_settings
from app.db import connect, init_db, reset_db, transaction
from app.ingestion.cibc_csv import parse_cibc_holdings, parse_cibc_transactions
from app.ingestion.ibkr_flex import (
    FlexClient,
    parse_flex_open_position_sets,
    parse_flex_statement_metadata,
    parse_flex_cash_reports,
    parse_flex_change_in_nav,
    parse_flex_daily_nav,
    parse_flex_position_values,
    parse_flex_positions,
    parse_flex_transactions,
    summarize_flex_xml,
    today_snapshot_date,
)
from app.ingestion.ibkr_gateway import GatewayAuthError, GatewayClient, current_fx_mark
from app.ingestion.reference_data import YFinanceProvider
from app.repository.cash import upsert_cash_balances
from app.repository.evidence import store_evidence
from app.repository.flex_positions import store_flex_open_positions
from app.repository.market_data import record_flex_close
from app.repository.nav import upsert_daily_nav, upsert_nav_summary
from app.repository.observations import append_fx_rate, append_price, instruments_for_price_refresh
from app.repository.position_values import replace_cibc_holdings, upsert_position_values
from app.repository.positions import rebuild_derived_state, record_reconciliation
from app.repository.runs import latest_run_time, record_run
from app.repository.transactions import append_transactions
from app.services.instruments import enrich_missing_instruments
from app.services.market_data import refresh_market_data, shared_flex_close
from app.services.portfolio import get_portfolio
from app.services.valuation import build_dashboard_data


router = APIRouter()
templates = Jinja2Templates(directory="templates")


def _short_id(value: str) -> str:
    if len(value) <= 4:
        return value
    return "...%s" % value[-4:]


def _login_error(login_name: str, query_id: str, exc: Exception) -> RuntimeError:
    return RuntimeError(
        "IBKR Flex %s failed for query_id %s: %s"
        % (login_name, _short_id(query_id), exc)
    )


def _ingest_flex_xml(conn, xml_text: str, source_key: str, ingest_kind: str = "api"):
    summary = summarize_flex_xml(xml_text)
    metadata = parse_flex_statement_metadata(xml_text)
    snapshot_date = metadata.to_date or today_snapshot_date()
    ingested_at = dt.datetime.utcnow().replace(microsecond=0).isoformat()
    evidence = store_evidence(
        conn,
        xml_text,
        source_key,
        ingest_kind,
        metadata.to_date,
        metadata.when_generated,
        ingested_at,
        metadata.pnl_ready,
        metadata.pnl_message,
        metadata.pnl_warning,
    )
    parsed_transactions = parse_flex_transactions(xml_text, source="ibkr_flex_%s" % source_key)
    parsed_positions = parse_flex_positions(xml_text)
    parsed_position_values = parse_flex_position_values(xml_text)
    open_position_sets = parse_flex_open_position_sets(xml_text) if metadata.alignment_close else {}
    if not metadata.pnl_ready:
        parsed_position_values = [_without_cad_pnl(value) for value in parsed_position_values]
    parsed_cash_reports = parse_flex_cash_reports(xml_text)
    parsed_nav_summaries = parse_flex_change_in_nav(xml_text)
    parsed_daily_nav = parse_flex_daily_nav(xml_text)
    inserted = append_transactions(conn, parsed_transactions, evidence.content_hash)
    position_values = upsert_position_values(
        conn,
        parsed_position_values,
        snapshot_date,
        "IBKR Flex %s values" % source_key,
        metadata.when_generated,
        ingested_at,
        evidence.content_hash,
        flex_open_accounts=open_position_sets.keys(),
    )
    lots, positions = rebuild_derived_state(
        conn,
        snapshot_date,
        metadata.when_generated,
        ingested_at,
        evidence.content_hash,
    )
    reconciled = record_reconciliation(
        conn,
        parsed_positions,
        snapshot_date,
        "IBKR Flex %s positions" % source_key,
        metadata.when_generated,
        ingested_at,
        evidence.content_hash,
    )
    cash_balances = upsert_cash_balances(
        conn,
        parsed_cash_reports,
        snapshot_date,
        "IBKR Flex %s cash reports" % source_key,
        metadata.when_generated,
        ingested_at,
        evidence.content_hash,
    )
    nav_summaries = upsert_nav_summary(conn, parsed_nav_summaries, evidence.content_hash, ingested_at)
    daily_nav_rows = upsert_daily_nav(conn, parsed_daily_nav, evidence.content_hash, ingested_at)
    if metadata.alignment_close:
        record_flex_close(conn, source_key, dt.date.fromisoformat(metadata.alignment_close).isoformat())
        store_flex_open_positions(
            conn, open_position_sets, snapshot_date,
            metadata.when_generated, ingested_at, evidence.content_hash,
        )
    return {
        "summary": summary,
        "snapshot_date": snapshot_date,
        "statement_close": metadata.alignment_close,
        "statement_generated_at": metadata.when_generated,
        "pnl_ready": metadata.pnl_ready,
        "pnl_message": metadata.pnl_message,
        "pnl_warning": metadata.pnl_warning,
        "content_hash": evidence.content_hash,
        "evidence_id": evidence.evidence_id,
        "evidence_was_new": evidence.was_new,
        "transactions": len(parsed_transactions),
        "positions": len(parsed_positions),
        "position_values": len(parsed_position_values),
        "cash_reports": len(parsed_cash_reports),
        "nav_summaries": len(parsed_nav_summaries),
        "daily_nav": len(parsed_daily_nav),
        "inserted": inserted,
        "stored_position_values": position_values,
        "lots": lots,
        "derived_positions": positions,
        "reconciled": reconciled,
        "cash_balances": cash_balances,
        "stored_nav_summaries": nav_summaries,
        "stored_daily_nav": daily_nav_rows,
    }


def _without_cad_pnl(value):
    return replace(
        value,
        fifo_pnl_unrealized=None,
        unrealized_capital_gains_pnl=None,
        unrealized_fx_pnl=None,
    )


def _pnl_status_text(result) -> str:
    if not result["pnl_ready"]:
        return " CAD PnL pending for %s: %s" % (
            result["snapshot_date"],
            result["pnl_message"] or "IBKR P/L not ready.",
        )
    if result["pnl_warning"]:
        return " CAD PnL warning for %s: %s" % (result["snapshot_date"], result["pnl_warning"])
    return ""


def _section_summary(label: str, summary) -> str:
    return "%s sections: trades=%s executions=%s cash_txns=%s open_positions=%s cash_reports=%s nav_summaries=%s daily_nav=%s" % (
        label,
        summary["Trade"],
        summary["Execution"],
        summary["CashTransaction"],
        summary["OpenPosition"] + summary["Position"],
        summary["CashReportCurrency"] or summary["CashReport"],
        summary["ChangeInNAV"],
        summary["EquitySummaryByReportDateInBase"],
    )


def settings_dep() -> Settings:
    return get_settings()


def db_conn(settings: Settings = Depends(settings_dep)):
    conn = connect(settings.database_path)
    init_db(conn)
    try:
        yield conn
    finally:
        conn.close()


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, conn=Depends(db_conn)):
    return templates.TemplateResponse(
        "dashboard.html",
        {"request": request, "data": build_dashboard_data(conn), "active": "ledger"},
    )


@router.get("/health")
def health(conn=Depends(db_conn)):
    row = conn.execute("SELECT COUNT(*) AS count FROM accounts").fetchone()
    txn_row = conn.execute("SELECT COUNT(*) AS count FROM transactions").fetchone()
    return {"ok": True, "accounts": row["count"], "transactions": txn_row["count"]}


@router.post("/dev/reset-db")
def reset_database(conn=Depends(db_conn)):
    reset_db(conn)
    record_run(conn, "dev_reset", "success", "Reset local development database.")
    conn.commit()
    return RedirectResponse("/", status_code=303)


@router.post("/refresh/transactions")
def refresh_transactions(settings: Settings = Depends(settings_dep), conn=Depends(db_conn)):
    return _refresh_transactions_for_logins(settings, conn, None)


@router.post("/refresh/transactions/{login_name}")
def refresh_transactions_for_login(
    login_name: str,
    settings: Settings = Depends(settings_dep),
    conn=Depends(db_conn),
):
    return _refresh_transactions_for_logins(settings, conn, [login_name.lower()])


def _refresh_transactions_for_logins(settings: Settings, conn, requested_logins):
    if not settings.flex_logins:
        with transaction(conn):
            record_run(conn, "transactions", "skipped", "No IBKR Flex credentials configured.")
        return RedirectResponse("/", status_code=303)
    if requested_logins is None:
        login_items = list(settings.flex_logins.items())
        run_label = "all"
    else:
        login_items = [
            (login_name, login)
            for login_name, login in settings.flex_logins.items()
            if login_name in requested_logins
        ]
        run_label = ",".join(requested_logins)
    if not login_items:
        with transaction(conn):
            record_run(
                conn,
                "transactions",
                "failed",
                "No configured Flex login matched requested login(s): %s." % run_label,
            )
        return RedirectResponse("/", status_code=303)
    cooldown_remaining = _refresh_cooldown_remaining(conn, settings.flex_refresh_cooldown_seconds)
    if cooldown_remaining > 0:
        with transaction(conn):
            record_run(
                conn,
                "transactions",
                "skipped",
                "Refresh skipped: cooldown active (%.0fs remaining). Avoid rapid repeat refreshes."
                % cooldown_remaining,
            )
        return RedirectResponse("/", status_code=303)

    client = FlexClient(settings.flex_base_url)
    inserted = 0
    reconciled = 0
    cash_balances = 0
    position_values = 0
    parsed_transactions_count = 0
    parsed_positions_count = 0
    parsed_position_values_count = 0
    parsed_cash_reports_count = 0
    section_counts = []
    failures = []
    statement_closes = {}
    refreshed_logins = 0
    lots = 0
    positions = 0
    for index, (login_name, login) in enumerate(login_items):
        try:
            xml_text = client.fetch_statement(login.token, login.query_id)
            with transaction(conn):
                result = _ingest_flex_xml(conn, xml_text, login_name, "api")
            section_counts.append(_section_summary(login_name, result["summary"]))
            section_counts.append(
                "%s statement_date=%s evidence=%s:%s%s"
                % (
                    login_name,
                    result["snapshot_date"],
                    "new" if result["evidence_was_new"] else "same",
                    _short_id(result["content_hash"]),
                    _pnl_status_text(result),
                )
            )
            inserted += result["inserted"]
            position_values += result["stored_position_values"]
            lots = result["lots"]
            positions = result["derived_positions"]
            reconciled += result["reconciled"]
            cash_balances += result["cash_balances"]
            parsed_transactions_count += result["transactions"]
            parsed_positions_count += result["positions"]
            parsed_position_values_count += result["position_values"]
            parsed_cash_reports_count += result["cash_reports"]
            statement_closes[login_name] = result["statement_close"]
            refreshed_logins += 1
        except Exception as exc:
            failures.append(str(_login_error(login_name, login.query_id, exc)))
        if index < len(login_items) - 1 and settings.flex_inter_login_delay_seconds > 0:
            time.sleep(settings.flex_inter_login_delay_seconds)

    status = "success"
    hint = ""
    if refreshed_logins == 0:
        status = "failed"
        hint = " No Flex logins refreshed."
    elif failures:
        status = "partial_success"
        hint = " Some Flex logins failed; previously stored data for failed logins was left unchanged."
    elif "CAD PnL pending" in " ".join(section_counts):
        status = "cad_pnl_pending"
        hint = " One or more statements were ingested with IBKR CAD PnL pending."
    elif parsed_transactions_count == 0 and parsed_positions_count > 0:
        status = "needs_transaction_history"
        hint = " Broker positions were found, but no trades/cash flows were parsed; expand the Flex query sections/date range."
    failure_text = " Failures: %s" % " | ".join(failures) if failures else ""
    with transaction(conn):
        record_run(
            conn,
            "transactions",
            status,
            (
                "Refreshed %s/%s Flex logins. Parsed %s transactions/%s broker positions/%s position values/%s cash reports; "
                "inserted %s transactions; rebuilt %s lots/%s positions; stored %s position values/%s cash balances; "
                "reconciled %s position rows.%s %s%s"
            )
            % (
                refreshed_logins,
                len(login_items),
                parsed_transactions_count,
                parsed_positions_count,
                parsed_position_values_count,
                parsed_cash_reports_count,
                inserted,
                lots,
                positions,
                position_values,
                cash_balances,
                reconciled,
                hint,
                " | ".join(section_counts),
                failure_text,
            ),
        )
    if requested_logins is None:
        close = shared_flex_close(conn, settings.flex_logins)
        if close and refreshed_logins == len(login_items) and set(statement_closes.values()) == {close}:
            _run_market_refresh(settings, conn)
        else:
            details = ", ".join(
                f"{name}: {statement_closes.get(name) or 'no dated statement'}"
                for name, _ in login_items
            )
            with transaction(conn):
                record_run(conn, "market_data", "skipped", f"Waiting for a shared Flex close. {details}")
    return RedirectResponse("/", status_code=303)


def _run_market_refresh(settings: Settings, conn) -> None:
    try:
        refresh_market_data(conn, settings.flex_logins, get_portfolio(conn).holdings)
    except Exception as exc:
        with transaction(conn):
            record_run(conn, "market_data", "failed", str(exc))


@router.post("/refresh/market-data")
def refresh_market_data_route(settings: Settings = Depends(settings_dep), conn=Depends(db_conn)):
    _run_market_refresh(settings, conn)
    return RedirectResponse("/", status_code=303)


def _refresh_cooldown_remaining(conn, cooldown_seconds: float) -> float:
    if cooldown_seconds <= 0:
        return 0.0
    last_run = latest_run_time(conn, "transactions")
    if last_run is None:
        return 0.0
    elapsed = (dt.datetime.utcnow() - last_run).total_seconds()
    return max(0.0, cooldown_seconds - elapsed)


@router.post("/upload/cibc")
async def upload_cibc(file: UploadFile = File(...), conn=Depends(db_conn)):
    try:
        content = (await file.read()).decode("utf-8-sig")
        transactions = parse_cibc_transactions(content)
        with transaction(conn):
            inserted = append_transactions(conn, transactions)
            lots, positions = rebuild_derived_state(conn, today_snapshot_date())
            record_run(
                conn,
                "cibc_csv",
                "success",
                "Inserted %s transactions; rebuilt %s lots/%s positions." % (inserted, lots, positions),
            )
    except Exception as exc:
        with transaction(conn):
            record_run(conn, "cibc_csv", "failed", str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/upload/cibc-holdings")
async def upload_cibc_holdings(file: UploadFile = File(...), conn=Depends(db_conn)):
    try:
        content = (await file.read()).decode("utf-8-sig")
        snapshot = parse_cibc_holdings(content)
        ingested_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        with transaction(conn):
            count = replace_cibc_holdings(conn, snapshot, ingested_at)
            record_run(
                conn, "cibc_holdings", "success",
                f"Loaded {count} CIBC holdings from the {snapshot.snapshot_date} report.",
            )
    except Exception as exc:
        with transaction(conn):
            record_run(conn, "cibc_holdings", "failed", str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/upload/flex")
async def upload_flex(
    file: UploadFile = File(...),
    source_label: str = Form("manual"),
    conn=Depends(db_conn),
):
    safe_label = "".join(ch.lower() if ch.isalnum() else "_" for ch in source_label).strip("_") or "manual"
    source_key = "manual_%s" % safe_label
    try:
        xml_text = (await file.read()).decode("utf-8-sig")
        with transaction(conn):
            result = _ingest_flex_xml(conn, xml_text, source_key, "manual")
            record_run(
                conn,
                "flex_xml_upload",
                "cad_pnl_pending" if not result["pnl_ready"] else "success",
                (
                    "Uploaded %s. Parsed %s transactions/%s broker positions/%s position values/%s cash reports; "
                    "inserted %s transactions; rebuilt %s lots/%s positions; stored %s position values/%s cash balances; "
                    "reconciled %s position rows. statement_date=%s evidence=%s:%s.%s %s"
                )
                % (
                    source_key,
                    result["transactions"],
                    result["positions"],
                    result["position_values"],
                    result["cash_reports"],
                    result["inserted"],
                    result["lots"],
                    result["derived_positions"],
                    result["stored_position_values"],
                    result["cash_balances"],
                    result["reconciled"],
                    result["snapshot_date"],
                    "new" if result["evidence_was_new"] else "same",
                    _short_id(result["content_hash"]),
                    _pnl_status_text(result),
                    _section_summary(source_key, result["summary"]),
                ),
            )
    except Exception as exc:
        with transaction(conn):
            record_run(conn, "flex_xml_upload", "failed", str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/refresh/prices")
def refresh_prices(settings: Settings = Depends(settings_dep), conn=Depends(db_conn)):
    client = GatewayClient(settings.gateway_base_url)
    priced = 0
    try:
        rows = instruments_for_price_refresh(conn)
        with transaction(conn):
            for row in rows:
                mark = client.fetch_eod_price(str(row["conid"]), row["currency"])
                append_price(conn, row["id"], mark.as_of, mark.price, mark.currency, "ibkr_history")
                priced += 1
            fx_mark = current_fx_mark(settings.manual_usdcad_rate)
            if fx_mark is not None:
                append_fx_rate(conn, "USDCAD", fx_mark.as_of, fx_mark.price, "manual_env")
            record_run(
                conn,
                "prices",
                "success",
                "Appended %s price rows%s."
                % (priced, " and USDCAD FX" if fx_mark is not None else ""),
            )
    except GatewayAuthError as exc:
        with transaction(conn):
            record_run(conn, "prices", "auth_required", str(exc))
    except Exception as exc:
        with transaction(conn):
            record_run(conn, "prices", "failed", str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/refresh/reference")
def refresh_reference(conn=Depends(db_conn)):
    try:
        with transaction(conn):
            count = enrich_missing_instruments(conn, YFinanceProvider())
            record_run(conn, "reference", "success", "Enriched %s instruments." % count)
    except Exception as exc:
        with transaction(conn):
            record_run(conn, "reference", "failed", str(exc))
    return RedirectResponse("/", status_code=303)
