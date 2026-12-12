import datetime as dt
import math
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Optional

from app.ingestion.market_data import fetch_eod, yahoo_listing
from app.repository import market_data as repo
from app.repository.db import transaction
from app.repository.position_values import CIBC_HOLDINGS_SOURCE
from app.repository.runs import record_run


def _login_closes(conn: sqlite3.Connection, logins: Iterable[str]) -> dict[str, Optional[str]]:
    dates = repo.flex_close_dates(conn)
    return {
        login: max(filter(None, (dates.get(login), dates.get(f"manual_{login}"))), default=None)
        for login in logins
    }


def shared_flex_close(conn: sqlite3.Connection, logins: Iterable[str]) -> Optional[str]:
    closes = set(_login_closes(conn, logins).values())
    if len(closes) == 1 and None not in closes:
        return closes.pop()
    return None


def compute_lookback_start(alignment_date: str, latest_date: Optional[str]) -> str:
    start = dt.date.fromisoformat(alignment_date) - dt.timedelta(days=7)
    if latest_date:
        start = min(start, dt.date.fromisoformat(latest_date) + dt.timedelta(days=1))
    return start.isoformat()


def _sessions(calendar: str, start: str, end: str) -> set[str]:
    import exchange_calendars

    exchange = exchange_calendars.get_calendar(calendar)
    return {day.date().isoformat() for day in exchange.sessions_in_range(start, end)}


def _expected_close(calendar: str, date: str) -> str:
    import exchange_calendars

    exchange = exchange_calendars.get_calendar(calendar)
    return exchange.date_to_session(date, direction="previous").date().isoformat()


def refresh_market_data(conn, logins, holdings) -> None:
    close = shared_flex_close(conn, logins)
    if close is None:
        details = ", ".join(
            f"{login}: {date or 'no dated statement'}" for login, date in _login_closes(conn, logins).items()
        )
        with transaction(conn):
            record_run(
                conn, "market_data", "skipped",
                f"Waiting for a shared Flex close. {details}" if details else "No Flex logins configured.",
            )
        return

    targets = {
        row.instrument_id: (row.symbol, row.currency, row.listing_exchange)
        for row in holdings
        if row.asset_class in {"EQUITY", "ETF"} and row.account_broker in {"IBKR", "CIBC"}
    }
    seeds = repo.cibc_seed_rows(conn, CIBC_HOLDINGS_SOURCE)
    seed_dates = {}
    for seed in seeds:
        seed_dates[seed["instrument_id"]] = min(
            seed["snapshot_date"], seed_dates.get(seed["instrument_id"], seed["snapshot_date"]),
        )
    pulls = {}
    issues = {}
    for instrument_id, (symbol, currency, exchange) in targets.items():
        listing = yahoo_listing(symbol, currency, exchange)
        if listing is None:
            issues[instrument_id] = f"{symbol}: unsupported Yahoo listing"
            continue
        cursor = repo.market_cursor(conn, instrument_id, currency)
        start = compute_lookback_start(close, cursor["latest"])
        if cursor["retry_from"]:
            start = min(start, cursor["retry_from"])
        # An older CSV needs split coverage from its report date before applying newer marks.
        if instrument_id in seed_dates:
            seed_date = seed_dates[instrument_id]
            if seed_date < start:
                missing = _sessions(listing.calendar, seed_date, close) - repo.market_dates(
                    conn, instrument_id, currency, seed_date, close,
                )
                start = min(start, min(missing, default=start))
        sessions = _sessions(listing.calendar, start, close)
        try:
            bars = fetch_eod(instrument_id, listing.ticker, start, close)
            if any(bar.currency != currency for bar in bars):
                raise ValueError("quote currency mismatch")
            bars = [
                bar for bar in bars
                if bar.instrument_id == instrument_id and bar.date in sessions
                and math.isfinite(bar.close) and bar.close > 0
            ]
            if not bars and sessions:
                issues[instrument_id] = f"{symbol}: Yahoo returned no usable bars"
        except Exception as exc:
            issues[instrument_id] = f"{symbol}: {exc}"
            bars = []
        pulls[instrument_id] = (currency, start, sessions, bars)

    inserted = 0
    current = 0
    with transaction(conn):
        conn.execute("BEGIN IMMEDIATE")
        for instrument_id, (currency, start, sessions, bars) in pulls.items():
            inserted += repo.store_bars(conn, bars)
            missing = sessions - repo.market_dates(conn, instrument_id, currency, start, close)
            cursor = repo.market_cursor(conn, instrument_id, currency)
            older_gap = cursor["retry_from"]
            if older_gap and older_gap < start:
                missing.add(older_gap)
            repo.set_market_gap(conn, instrument_id, min(missing, default=None))
            if missing:
                symbol = targets[instrument_id][0]
                issues.setdefault(instrument_id, f"{symbol}: missing bars from {min(missing)}")
            if bars or not missing:
                current += 1

        still_aligned = shared_flex_close(conn, logins) == close
        if still_aligned:
            repriced, held = _reprice_cibc(conn, close)
            summary = f"Updated {repriced} CIBC marks; held {held}."
        else:
            summary = "CIBC valuation held because Flex dates changed during the pull."
        status = "success"
        if issues:
            status = "partial_success" if current else "failed"
        elif not still_aligned or held:
            status = "partial_success"
        detail = " | ".join(issues.values())
        record_run(
            conn, "market_data", status,
            f"Flex close {close}. Stored {inserted} new bars for {len(targets)} listings. "
            f"{summary}" + (f" {detail}" if detail else ""),
        )


def _reprice_cibc(conn, alignment_date: str) -> tuple[int, int]:
    aligned_fx = repo.aligned_flex_fx(conn, alignment_date)
    repriced = held = 0
    for seed in repo.cibc_seed_rows(conn, CIBC_HOLDINGS_SOURCE):
        if seed["alignment_date"] and alignment_date < seed["alignment_date"]:
            held += 1
            continue
        currency = seed["native_currency"]
        listing = yahoo_listing(seed["symbol"], currency, seed["listing_exchange"])
        if alignment_date < seed["snapshot_date"]:
            status = "Flex close predates the CSV report"
        elif listing is None:
            status = "Unsupported Yahoo listing"
        elif repo.has_split(conn, seed["instrument_id"], currency, seed["snapshot_date"], alignment_date):
            status = "Split since CSV report; upload a new holdings CSV"
        else:
            expected = _expected_close(listing.calendar, alignment_date)
            bar = repo.get_eod(conn, seed["instrument_id"], expected, currency)
            if expected < seed["snapshot_date"]:
                status = "Market close predates the CSV report"
            elif bar is None:
                status = f"Missing Yahoo close for {expected}"
            elif _sessions(listing.calendar, seed["snapshot_date"], expected) - repo.market_dates(
                conn, seed["instrument_id"], currency, seed["snapshot_date"], expected,
            ):
                status = "Price history incomplete since CSV report"
            else:
                fx = 1.0 if currency == "CAD" else aligned_fx or seed["fx_rate_to_base"]
                if fx:
                    source = "CAD" if currency == "CAD" else "IBKR Flex" if aligned_fx else "CIBC CSV"
                    repo.accept_cibc_mark(conn, seed["id"], alignment_date, bar, fx, source)
                    repriced += 1
                    continue
                status = "Missing USD/CAD rate"
        repo.flag_cibc_mark(conn, seed["id"], alignment_date, status)
        held += 1
    return repriced, held


@dataclass(frozen=True)
class PriceCheck:
    account_label: str
    symbol: str
    date: str
    currency: str
    flex_price: float
    market_price: Optional[float]
    diff_pct: Optional[float]


def price_check_warnings(conn, holdings) -> list[PriceCheck]:
    checks = []
    for position in holdings:
        if position.account_broker != "IBKR" or position.price is None or not position.snapshot_date:
            continue
        bar = repo.get_eod(conn, position.instrument_id, position.snapshot_date, position.currency)
        market_price = bar["close"] if bar else None
        diff = ((position.price - market_price) / market_price * 100) if bar else None
        if diff is None or abs(diff) > 1.0:
            checks.append(PriceCheck(
                position.account_label, position.symbol, position.snapshot_date, position.currency,
                position.price, market_price, diff,
            ))
    return checks
