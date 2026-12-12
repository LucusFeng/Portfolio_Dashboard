import datetime as dt
import math
import re
from dataclasses import dataclass
from typing import Optional

from app.models import MarketDataBar


@dataclass(frozen=True)
class YahooListing:
    ticker: str
    calendar: str


def yahoo_listing(symbol: str, currency: str, exchange: Optional[str]) -> Optional[YahooListing]:
    exchange = (exchange or "").strip().upper()
    symbol = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]+(?:[ .-][A-Z0-9]+)*", symbol):
        return None
    if currency == "CAD" and (symbol.endswith(".TO") or exchange in {"TSX", "TSE", "XTSE", "TORONTO"}):
        ticker = symbol.removesuffix(".TO").replace(".", "-").replace(" ", "-") + ".TO"
        return YahooListing(ticker, "XTSE")
    if currency == "CAD" and (symbol.endswith(".V") or exchange in {"TSXV", "VENTURE", "XTSX"}):
        ticker = symbol.removesuffix(".V").replace(".", "-").replace(" ", "-") + ".V"
        return YahooListing(ticker, "XTSE")
    if currency == "USD" and exchange in {
        "", "NASDAQ", "NYSE", "ARCA", "NYSEARCA", "NYSE ARCA", "AMEX", "NYSE AMERICAN",
        "BATS", "CBOE", "XNYS", "XNAS", "ARCX", "XASE", "BZX", "IEX", "ISLAND",
    } and not symbol.endswith((".TO", ".V")):
        return YahooListing(symbol.replace(".", "-").replace(" ", "-"), "XNYS")
    return None


def _number(value) -> Optional[float]:
    if value is None:
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def fetch_eod(instrument_id: int, ticker: str, start: str, end: str) -> list[MarketDataBar]:
    import yfinance as yf

    instrument = yf.Ticker(ticker)
    frame = instrument.history(
        start=start, end=(dt.date.fromisoformat(end) + dt.timedelta(days=1)).isoformat(),
        interval="1d", auto_adjust=False, actions=True, timeout=10, raise_errors=True,
    )
    if frame.empty:
        return []
    currency = instrument.get_history_metadata().get("currency")
    if not currency:
        raise ValueError("Yahoo quote currency is missing.")
    bars = []
    for timestamp, row in frame.iterrows():
        date = timestamp.date().isoformat()
        close = _number(row.get("Close"))
        if not start <= date <= end or close is None or close <= 0:
            continue
        bars.append(MarketDataBar(
            instrument_id=instrument_id, yahoo_ticker=ticker, date=date, currency=currency,
            close=close, open=_number(row.get("Open")), high=_number(row.get("High")),
            low=_number(row.get("Low")), adjusted_close=_number(row.get("Adj Close")),
            volume=_number(row.get("Volume")), split_ratio=_number(row.get("Stock Splits")),
        ))
    return bars
