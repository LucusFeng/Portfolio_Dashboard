from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

import sqlite3

from app.repository.market_data import aligned_flex_fx
from app.repository.nav import latest_nav_summary
from app.repository.observations import latest_fx_rate
from app.repository.portfolio import latest_position_marks, latest_reconciliation_warnings
from app.repository.runs import latest_run_message


@dataclass(frozen=True)
class HoldingRow:
    account_id: Optional[int]
    instrument_id: int
    account_broker: Optional[str]
    account_label: str
    symbol: str
    name: str
    asset_class: str
    currency: str
    quantity: float
    derived_quantity: Optional[float]
    avg_cost: Optional[float]
    cost_basis: Optional[float]
    cost_basis_cad: Optional[float]
    price: Optional[float]
    market_value: Optional[float]
    market_value_cad: Optional[float]
    unrealized_pnl: Optional[float]
    unrealized_pnl_cad: Optional[float]
    value_source: str
    stale_reason: Optional[str]
    snapshot_date: Optional[str] = None
    statement_generated_at: Optional[str] = None
    ingested_at: Optional[str] = None
    cad_pnl_status: Optional[str] = None
    pnl_message: Optional[str] = None
    pct_return_usd: Optional[float] = None
    weight_by_value: Optional[float] = None
    weight_by_cost: Optional[float] = None
    price_source: Optional[str] = None
    listing_exchange: Optional[str] = None
    market_bar_date: Optional[str] = None
    market_fx_source: Optional[str] = None


@dataclass(frozen=True)
class AccountSummary:
    account_id: int
    account_broker: str
    account_label: str
    market_value_cad: float
    missing_prices: int
    snapshot_date: Optional[str] = None
    statement_generated_at: Optional[str] = None
    ingested_at: Optional[str] = None
    cad_pnl_pending: int = 0
    twr_pct: Optional[float] = None
    cash_value_cad: Optional[float] = None
    total_value_cad: Optional[float] = None
    contributions_total_cad: Optional[float] = None
    simple_return_pct: Optional[float] = None
    has_cibc_seed_marks: bool = False
    mixed_mark_dates: bool = False


@dataclass(frozen=True)
class ReconciliationWarning:
    account_label: str
    symbol: str
    broker_quantity: float
    derived_quantity: float
    difference: float


@dataclass(frozen=True)
class PortfolioData:
    holdings: List[HoldingRow]
    account_summaries: List[AccountSummary]
    consolidated: List[HoldingRow]
    grand_total_cad: float
    latest_fx_rate: Optional[float]
    last_ingestion_message: Optional[str]
    reconciliation_warnings: List[ReconciliationWarning]
    as_of_date: Optional[str]
    has_mixed_snapshot_dates: bool
    has_pending_cad_pnl: bool


@dataclass(frozen=True)
class PortfolioFreshness:
    as_of_date: Optional[str]
    has_mixed_snapshot_dates: bool
    has_pending_cad_pnl: bool
    last_ingestion_message: Optional[str]


def to_cad(value: float, currency: str, usdcad: Optional[float]) -> Optional[float]:
    if currency.upper() == "CAD":
        return value
    if currency.upper() == "USD" and usdcad is not None:
        return value * usdcad
    return None


def _holding(
    row: sqlite3.Row, usdcad: Optional[float], cibc_pnl_fx: Optional[float],
) -> HoldingRow:
    flex_value_base = row["flex_value_base"]
    flex_value_native = row["flex_value_native"]
    has_flex_value = flex_value_base is not None and flex_value_native is not None
    currency = row["flex_native_currency"] or row["price_currency"] or row["instrument_currency"]
    price = row["price"]
    value_source = row["value_source"]
    snapshot_date = row["snapshot_date"]
    position_fx = row["position_fx_rate"]

    market_value = None
    market_value_cad = None
    unrealized_pnl = None
    unrealized_pnl_cad = None
    stale_reason = None
    cost_basis = float(row["cost_basis"]) if row["cost_basis"] is not None else None
    pnl_ready = row["pnl_ready"]
    cad_pnl_status = None
    pnl_message = row["pnl_message"] or row["pnl_warning"]

    if has_flex_value:
        market_value = float(flex_value_native)
        market_value_cad = float(flex_value_base)
        unrealized_pnl_cad = (
            float(row["flex_unrealized_pnl_cad"]) if row["flex_unrealized_pnl_cad"] is not None else None
        )
        if unrealized_pnl_cad is None:
            cad_pnl_status = "pending" if pnl_ready == 0 else "missing"
        else:
            cad_pnl_status = "ready"
        if cost_basis is not None:
            unrealized_pnl = market_value - cost_basis
    elif row["account_broker"] == "IBKR":
        stale_reason = "missing Flex value"
    elif price is None:
        stale_reason = "missing price"
    else:
        market_value = float(row["quantity"]) * float(price)
        market_value_cad = to_cad(market_value, currency, usdcad)
        if market_value_cad is None:
            stale_reason = "missing FX"
        if row["avg_cost"] is not None:
            unrealized_pnl = market_value - (float(row["quantity"]) * float(row["avg_cost"]))
            unrealized_pnl_cad = to_cad(unrealized_pnl, currency, usdcad)

    if market_value is not None and cost_basis is None:
        stale_reason = "missing cost basis"

    if value_source == "CIBC":
        market_price = row["market_price"]
        if market_price is not None:
            price = market_price
            snapshot_date = row["market_bar_date"]
            value_source = "CIBC Yahoo EOD"
            position_fx = row["market_fx_rate"]
            market_value = float(row["quantity"]) * market_price
            market_value_cad = market_value * position_fx
            unrealized_pnl = market_value - cost_basis if cost_basis is not None else None
        if unrealized_pnl is not None:
            unrealized_pnl_cad = to_cad(unrealized_pnl, currency, cibc_pnl_fx)
            cad_pnl_status = "ready" if unrealized_pnl_cad is not None else "missing"
        stale_reason = row["market_status"] or stale_reason

    cost_fx = position_fx if row["value_source"] == "CIBC" else usdcad
    cost_basis_cad = to_cad(cost_basis, currency, cost_fx) if cost_basis is not None else None
    pct_return_usd = None
    if market_value is not None and cost_basis is not None and abs(cost_basis) > 1e-9:
        pct_return_usd = ((market_value - cost_basis) / cost_basis) * 100.0

    return HoldingRow(
        account_id=int(row["account_id"]),
        instrument_id=int(row["instrument_id"]),
        account_broker=row["account_broker"],
        account_label=row["account_label"],
        symbol=row["symbol"],
        name=row["name"] or row["symbol"],
        asset_class=row["asset_class"],
        currency=currency,
        quantity=float(row["quantity"]),
        derived_quantity=float(row["derived_quantity"]) if row["derived_quantity"] is not None else None,
        avg_cost=float(row["avg_cost"]) if row["avg_cost"] is not None else None,
        cost_basis=cost_basis,
        cost_basis_cad=cost_basis_cad,
        price=float(price) if price is not None else None,
        market_value=market_value,
        market_value_cad=market_value_cad,
        unrealized_pnl=unrealized_pnl,
        unrealized_pnl_cad=unrealized_pnl_cad,
        value_source=value_source,
        stale_reason=stale_reason,
        snapshot_date=snapshot_date,
        statement_generated_at=row["statement_generated_at"],
        ingested_at=row["ingested_at"],
        cad_pnl_status=cad_pnl_status,
        pnl_message=pnl_message,
        pct_return_usd=pct_return_usd,
        listing_exchange=row["listing_exchange"],
        market_bar_date=row["market_bar_date"],
        market_fx_source=row["market_fx_source"],
    )


def _consolidate(holdings: List[HoldingRow]) -> List[HoldingRow]:
    grouped: Dict[Tuple[int, str], Dict[str, object]] = {}
    for holding in holdings:
        key = (holding.instrument_id, holding.currency)
        bucket = grouped.setdefault(
            key,
            {
                "sample": holding,
                "quantity": 0.0,
                "market_value": 0.0,
                "market_value_cad": 0.0,
                "unrealized_pnl": 0.0,
                "missing_native_pnl": False,
                "unrealized_pnl_cad": 0.0,
                "cost_basis": 0.0,
                "cost_basis_cad": 0.0,
                "missing_cost_basis": False,
                "missing": False,
                "dates": set(),
                "prices": set(),
                "ibkr_holdings": [],
                "sources": set(),
                "cad_pnl_pending": False,
                "cad_pnl_missing": False,
            },
        )
        bucket["quantity"] = float(bucket["quantity"]) + holding.quantity
        if holding.snapshot_date:
            bucket["dates"].add(holding.snapshot_date)
        bucket["prices"].add(holding.price)
        if holding.account_broker == "IBKR":
            bucket["ibkr_holdings"].append(holding)
        bucket["sources"].add(holding.value_source)
        if holding.market_value is None or holding.market_value_cad is None:
            bucket["missing"] = True
        else:
            bucket["market_value"] = float(bucket["market_value"]) + holding.market_value
            bucket["market_value_cad"] = float(bucket["market_value_cad"]) + holding.market_value_cad
        if holding.cost_basis is None:
            bucket["missing_cost_basis"] = True
        else:
            bucket["cost_basis"] = float(bucket["cost_basis"]) + holding.cost_basis
            if holding.cost_basis_cad is not None:
                bucket["cost_basis_cad"] = float(bucket["cost_basis_cad"]) + holding.cost_basis_cad
        if holding.unrealized_pnl is not None:
            bucket["unrealized_pnl"] = float(bucket["unrealized_pnl"]) + holding.unrealized_pnl
        else:
            bucket["missing_native_pnl"] = True
        if holding.cad_pnl_status == "pending":
            bucket["cad_pnl_pending"] = True
        elif holding.unrealized_pnl_cad is not None:
            bucket["unrealized_pnl_cad"] = float(bucket["unrealized_pnl_cad"]) + holding.unrealized_pnl_cad
        else:
            bucket["cad_pnl_missing"] = True

    rows = []
    for bucket in grouped.values():
        sample = bucket["sample"]
        assert isinstance(sample, HoldingRow)
        missing = bool(bucket["missing"])
        cad_pnl_pending = bool(bucket["cad_pnl_pending"])
        cad_pnl_missing = bool(bucket["cad_pnl_missing"])
        cad_pnl_status = "pending" if cad_pnl_pending else "missing" if cad_pnl_missing else "ready"
        snapshot_dates = sorted(bucket["dates"])
        prices = [price for price in bucket["prices"] if price is not None]
        different_marks = (
            len(prices) > 1
            and Decimal(str(max(prices))) - Decimal(str(min(prices))) >= Decimal("0.01")
        )
        total_cost_basis = float(bucket["cost_basis"])
        total_cost_basis_cad = float(bucket["cost_basis_cad"])
        pct_return_usd = None
        if not bool(bucket["missing_cost_basis"]) and abs(total_cost_basis) > 1e-9 and not missing:
            pct_return_usd = ((float(bucket["market_value"]) - total_cost_basis) / total_cost_basis) * 100.0
        # The quote follows Flex for IBKR holdings. The totals still sum each broker's values.
        if bucket["ibkr_holdings"]:
            price_row = max(
                (holding for holding in bucket["ibkr_holdings"] if holding.price is not None),
                key=lambda holding: (
                    holding.snapshot_date or "",
                    holding.statement_generated_at or "",
                    holding.ingested_at or "",
                ),
                default=None,
            )
        else:
            price_row = sample if len(bucket["prices"]) == 1 else None
        rows.append(
            HoldingRow(
                account_id=None,
                instrument_id=sample.instrument_id,
                account_broker=None,
                account_label="All accounts",
                symbol=sample.symbol,
                name=sample.name,
                asset_class=sample.asset_class,
                currency=sample.currency,
                quantity=float(bucket["quantity"]),
                derived_quantity=None,
                avg_cost=None,
                cost_basis=None if bool(bucket["missing_cost_basis"]) else total_cost_basis,
                cost_basis_cad=None if bool(bucket["missing_cost_basis"]) else total_cost_basis_cad,
                price=price_row.price if price_row is not None else None,
                price_source=(
                    price_row.value_source
                    if price_row is not None and price_row.price is not None else None
                ),
                market_value=None if missing else float(bucket["market_value"]),
                market_value_cad=None if missing else float(bucket["market_value_cad"]),
                unrealized_pnl=None if bucket["missing_native_pnl"] else float(bucket["unrealized_pnl"]),
                unrealized_pnl_cad=None if cad_pnl_pending or cad_pnl_missing else float(bucket["unrealized_pnl_cad"]),
                value_source=sample.value_source if len(bucket["sources"]) == 1 else "Mixed",
                stale_reason=(
                    "incomplete marks" if missing else
                    "mixed mark dates" if len(snapshot_dates) > 1 else
                    "different account marks" if different_marks else None
                ),
                snapshot_date=", ".join(snapshot_dates) if snapshot_dates else None,
                cad_pnl_status=cad_pnl_status,
                pct_return_usd=pct_return_usd,
            )
        )
    return sorted(rows, key=lambda item: item.symbol)


def _with_weights(holdings: List[HoldingRow]) -> List[HoldingRow]:
    value_total = sum(holding.market_value_cad or 0.0 for holding in holdings)
    cost_total = sum(holding.cost_basis_cad or 0.0 for holding in holdings)
    weighted = []
    for holding in holdings:
        weighted.append(
            replace(
                holding,
                weight_by_value=(holding.market_value_cad / value_total) if value_total > 1e-9 and holding.market_value_cad is not None else None,
                weight_by_cost=(holding.cost_basis_cad / cost_total) if cost_total > 1e-9 and holding.cost_basis_cad is not None else None,
            )
        )
    return weighted


def _get_holdings(conn: sqlite3.Connection, usdcad: Optional[float]) -> List[HoldingRow]:
    position_marks = latest_position_marks(conn)
    cibc_pnl_dates = {
        row["market_bar_date"]
        for row in position_marks
        if row["value_source"] == "CIBC" and row["flex_native_currency"] == "USD"
        and row["market_bar_date"] is not None
    }
    # CSV marks have no confirmed close date. Market marks can use Flex FX from their exact date.
    cibc_pnl_fx = {date: aligned_flex_fx(conn, date) for date in cibc_pnl_dates}
    return [
        _holding(row, usdcad, cibc_pnl_fx.get(row["market_bar_date"]))
        for row in position_marks
    ]


def _get_account_summaries(conn: sqlite3.Connection, holdings: List[HoldingRow]) -> List[AccountSummary]:
    nav_summaries = latest_nav_summary(conn)
    account_twr = {int(row["account_id"]): row["twr"] for row in nav_summaries}
    accounts: Dict[int, Dict[str, object]] = {}

    for holding in holdings:
        assert holding.account_id is not None
        bucket = accounts.setdefault(
            holding.account_id,
            {
                "account_label": holding.account_label,
                "account_broker": holding.account_broker,
                "market_value_cad": 0.0,
                "missing_prices": 0.0,
                "snapshot_dates": set(),
                "statement_generated_values": [],
                "ingested_values": [],
                "cad_pnl_pending": 0,
                "has_cibc_seed_marks": False,
            },
        )
        if holding.market_value_cad is None:
            bucket["missing_prices"] = float(bucket["missing_prices"]) + 1
        else:
            bucket["market_value_cad"] = float(bucket["market_value_cad"]) + holding.market_value_cad
        if holding.snapshot_date:
            bucket["snapshot_dates"].add(holding.snapshot_date)
        if holding.value_source == "CIBC":
            bucket["has_cibc_seed_marks"] = True
        if holding.statement_generated_at:
            bucket["statement_generated_values"].append(holding.statement_generated_at)
        if holding.ingested_at:
            bucket["ingested_values"].append(holding.ingested_at)
        if holding.cad_pnl_status == "pending":
            bucket["cad_pnl_pending"] = int(bucket["cad_pnl_pending"]) + 1

    for row in nav_summaries:
        account_id = int(row["account_id"])
        bucket = accounts.setdefault(
            account_id,
            {
                "account_label": row["account_label"],
                "account_broker": "IBKR",
                "market_value_cad": 0.0,
                "missing_prices": 0.0,
                "snapshot_dates": set(),
                "statement_generated_values": [],
                "ingested_values": [],
                "cad_pnl_pending": 0,
                "has_cibc_seed_marks": False,
            },
        )
        bucket["snapshot_dates"].add(row["to_date"])
        if row["ingested_at"]:
            bucket["ingested_values"].append(row["ingested_at"])

    return [
        AccountSummary(
            account_id=account_id,
            account_broker=str(values["account_broker"]),
            account_label=str(values["account_label"]),
            market_value_cad=float(values["market_value_cad"]),
            missing_prices=int(values["missing_prices"]),
            snapshot_date=max(values["snapshot_dates"]) if values["snapshot_dates"] else None,
            statement_generated_at=max(values["statement_generated_values"]) if values["statement_generated_values"] else None,
            ingested_at=max(values["ingested_values"]) if values["ingested_values"] else None,
            cad_pnl_pending=int(values["cad_pnl_pending"]),
            twr_pct=(
                float(account_twr[account_id])
                if account_twr.get(account_id) is not None
                else None
            ),
            has_cibc_seed_marks=bool(values["has_cibc_seed_marks"]),
            mixed_mark_dates=values["account_broker"] == "CIBC" and len(values["snapshot_dates"]) > 1,
        )
        for account_id, values in sorted(
            accounts.items(),
            key=lambda item: str(item[1]["account_label"]),
        )
    ]


def _freshness(conn: sqlite3.Connection, summaries: List[AccountSummary]) -> PortfolioFreshness:
    snapshot_dates = {summary.snapshot_date for summary in summaries if summary.snapshot_date}
    return PortfolioFreshness(
        as_of_date=max(snapshot_dates, default=None),
        has_mixed_snapshot_dates=len(snapshot_dates) > 1 or any(summary.mixed_mark_dates for summary in summaries),
        has_pending_cad_pnl=any(summary.cad_pnl_pending > 0 for summary in summaries),
        last_ingestion_message=latest_run_message(conn),
    )


def get_portfolio_freshness(conn: sqlite3.Connection) -> PortfolioFreshness:
    holdings = _get_holdings(conn, latest_fx_rate(conn))
    return _freshness(conn, _get_account_summaries(conn, holdings))


def get_portfolio(conn: sqlite3.Connection) -> PortfolioData:
    usdcad = latest_fx_rate(conn)
    holdings = _with_weights(_get_holdings(conn, usdcad))
    summaries = _get_account_summaries(conn, holdings)
    freshness = _freshness(conn, summaries)
    warnings = [
        ReconciliationWarning(
            row["account_label"],
            row["symbol"],
            float(row["broker_quantity"]),
            float(row["derived_quantity"]),
            float(row["difference"]),
        )
        for row in latest_reconciliation_warnings(conn)
    ]
    return PortfolioData(
        holdings=holdings,
        account_summaries=summaries,
        consolidated=_with_weights(_consolidate(holdings)),
        grand_total_cad=sum(summary.market_value_cad for summary in summaries),
        latest_fx_rate=usdcad,
        last_ingestion_message=freshness.last_ingestion_message,
        reconciliation_warnings=warnings,
        as_of_date=freshness.as_of_date,
        has_mixed_snapshot_dates=freshness.has_mixed_snapshot_dates,
        has_pending_cad_pnl=freshness.has_pending_cad_pnl,
    )
