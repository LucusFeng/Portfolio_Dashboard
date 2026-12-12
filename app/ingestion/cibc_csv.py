import csv
import datetime as dt
import math
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from io import StringIO
from typing import Dict, List, Optional

from app.models import ParsedCibcHoldings, ParsedInstrument, ParsedPositionValue, ParsedTransaction


def _pick(row: Dict[str, str], *names: str) -> Optional[str]:
    normalized = {
        key.strip().lower(): (value or "").strip()
        for key, value in row.items()
        if key is not None
    }
    for name in names:
        value = normalized.get(name.lower())
        if value not in (None, ""):
            return value
    return None


def _float(value: Optional[str]) -> Optional[float]:
    if value in (None, ""):
        return None
    return float(str(value).replace("$", "").replace(",", "").strip())


def _type(raw: str, amount: float) -> str:
    value = raw.upper()
    if "BUY" in value:
        return "BUY"
    if "SELL" in value:
        return "SELL"
    if "DIV" in value:
        return "DIVIDEND"
    if "FEE" in value:
        return "FEE"
    if "WITHDRAW" in value:
        return "WITHDRAWAL"
    if "DEPOSIT" in value or "CONTRIBUTION" in value:
        return "DEPOSIT"
    return "DEPOSIT" if amount >= 0 else "WITHDRAWAL"


def parse_cibc_transactions(csv_text: str, account_label: str = "TFSA") -> List[ParsedTransaction]:
    reader = csv.DictReader(StringIO(csv_text))
    transactions: List[ParsedTransaction] = []
    for index, row in enumerate(reader, start=1):
        date = _pick(row, "date", "transaction date", "trade date", "settlement date")
        raw_type = _pick(row, "type", "transaction type", "activity", "description") or ""
        amount = _float(_pick(row, "amount", "net amount", "net cash", "total"))
        currency = (_pick(row, "currency", "ccy") or "CAD").upper()
        if not date or amount is None:
            continue
        symbol = (_pick(row, "symbol", "ticker", "security symbol") or "").upper()
        quantity = _float(_pick(row, "quantity", "qty", "shares"))
        price = _float(_pick(row, "price", "trade price"))
        txn_type = _type(raw_type, amount)
        instrument = None
        if symbol:
            instrument = ParsedInstrument(
                asset_class="ETF" if symbol.endswith(".TO") else "EQUITY",
                symbol=symbol,
                name=_pick(row, "security", "security name", "description") or symbol,
                currency=currency,
            )
        transactions.append(
            ParsedTransaction(
                txn_date=date[:10],
                broker="CIBC",
                account_external_id=account_label,
                account_label=account_label,
                tax_type="TFSA",
                txn_type=txn_type,
                quantity=abs(quantity) if quantity is not None else None,
                price=price,
                amount=amount,
                currency=currency,
                source="cibc_csv",
                external_id=_pick(row, "id", "transaction id", "reference") or "cibc-%s-%s" % (date, index),
                instrument=instrument,
            )
        )
    return transactions


_HOLDINGS_TITLE = re.compile(r"(\S+)\s+(TFSA)\s*-\s*Combined Holdings", re.IGNORECASE)
_REPORT_TIMESTAMP = re.compile(
    r"(\w+ \d{1,2}, \d{4})(?:\s+(\d{1,2}:\d{2}(?::\d{2})? [AP]M)(?:\s+E[SD]?T)?)?",
    re.IGNORECASE,
)
_USD_CAD = re.compile(r"1\s*USD\s*=\s*([\d.]+)\s*CAD", re.IGNORECASE)
_HOLDINGS_COLUMNS = {
    "asset type", "currency held in", "symbol", "description", "quantity",
    "average cost", "closing price", "closing value", "book value",
}
_ASSET_CLASSES = {
    "equity": "EQUITY", "equities": "EQUITY", "etf": "ETF", "etfs": "ETF",
    "exchange traded funds": "ETF", "exchange-traded funds": "ETF",
}


def _holdings_number(value: str, field: str) -> Decimal:
    cleaned = value.replace("$", "").replace(",", "").strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    try:
        number = Decimal(cleaned)
        if number.is_finite() and math.isfinite(float(number)):
            return number
    except (InvalidOperation, OverflowError, ValueError):
        pass
    raise ValueError(f"Invalid CIBC {field}.")


def parse_cibc_holdings(csv_text: str) -> ParsedCibcHoldings:
    reader = csv.reader(StringIO(csv_text.lstrip("\ufeff")), strict=True)
    rows = [[cell.strip() for cell in row] for row in reader]
    title = next((row[0] for row in rows if row and row[0]), "")
    account = _HOLDINGS_TITLE.fullmatch(title)
    if account is None:
        raise ValueError("Expected a CIBC TFSA Combined Holdings export.")

    header_index = next(
        (index for index, row in enumerate(rows) if any(cell.lower() == "asset type" for cell in row)),
        None,
    )
    if header_index is None:
        raise ValueError("CIBC holdings column header is missing.")
    headers = [cell.lower() for cell in rows[header_index]]
    named_headers = [header for header in headers if header]
    if not _HOLDINGS_COLUMNS.issubset(headers) or len(named_headers) != len(set(named_headers)):
        raise ValueError("CIBC holdings columns are missing or duplicated.")

    preamble = rows[:header_index]
    report = next(
        (match for row in preamble if row and (match := _REPORT_TIMESTAMP.fullmatch(row[0]))),
        None,
    )
    if report is None:
        raise ValueError("CIBC holdings report date is missing.")
    try:
        date_format = "%B %d, %Y"
        if not report[2]:
            report_date = dt.datetime.strptime(report[1], date_format)
        else:
            time_format = "%I:%M:%S %p" if report[2].count(":") == 2 else "%I:%M %p"
            report_date = dt.datetime.strptime(f"{report[1]} {report[2]}", f"{date_format} {time_format}")
    except ValueError:
        raise ValueError("Invalid CIBC holdings report date or time.") from None

    fx = None
    for row in preamble:
        if row and row[0].lower() == "exchange rate":
            match = _USD_CAD.fullmatch(row[1]) if len(row) > 1 else None
            if match is None or (fx := _holdings_number(match[1], "USD/CAD exchange rate")) <= 0:
                raise ValueError("Invalid CIBC USD/CAD exchange rate.")
            break

    account_id, tax_type = account[1], account[2].upper()
    positions = []
    seen = set()
    totals = defaultdict(lambda: [Decimal(0), Decimal(0)])
    reached_end = False
    for row in rows[header_index + 1:]:
        if not any(row):
            reached_end = True
            continue
        if reached_end:
            raise ValueError("Unexpected data after the CIBC holdings table.")
        fields = dict(zip(headers, row))
        if not _HOLDINGS_COLUMNS.issubset(fields):
            raise ValueError("Incomplete CIBC holdings row.")
        if not fields.get("symbol"):
            if not fields.get("quantity") or _holdings_number(fields["quantity"], "quantity") == 0:
                continue
            raise ValueError("CIBC holding with a nonzero quantity is missing a symbol.")
        quantity = _holdings_number(fields.get("quantity", ""), "quantity")
        if quantity == 0:
            continue
        symbol = fields["symbol"].upper()
        currency = fields.get("currency held in", "").upper()
        asset_class = _ASSET_CLASSES.get(fields.get("asset type", "").lower())
        if quantity < 0 or asset_class is None or currency not in {"CAD", "USD"}:
            raise ValueError(f"Unsupported CIBC holding for {symbol}.")
        if (symbol, currency) in seen:
            raise ValueError(f"Duplicate CIBC holding for {symbol} ({currency}).")
        seen.add((symbol, currency))
        rate = Decimal(1) if currency == "CAD" else fx
        if rate is None:
            raise ValueError("CIBC USD holdings require the CSV's USD/CAD exchange rate.")
        average_cost = _holdings_number(fields.get("average cost", ""), "average cost")
        closing_price = _holdings_number(fields.get("closing price", ""), "closing price")
        closing_value = _holdings_number(fields.get("closing value", ""), "closing value")
        book_value = _holdings_number(fields.get("book value", ""), "book value")
        if min(average_cost, closing_price, closing_value, book_value) < 0:
            raise ValueError(f"Negative price or value for CIBC holding {symbol}.")
        base_value = closing_value * rate
        if not math.isfinite(float(base_value)):
            raise ValueError(f"Invalid CAD value for CIBC holding {symbol}.")
        totals[currency][0] += closing_value
        totals[currency][1] += book_value
        positions.append(ParsedPositionValue(
            account_id, f"CIBC {tax_type}", asset_class, symbol,
            fields.get("description") or symbol, currency,
            value_native=float(closing_value), value_base=float(base_value),
            fx_rate_to_base=float(rate), quantity=float(quantity), conid=None,
            mark_price=float(closing_price), cost_basis_price=float(average_cost),
            book_value_native=float(book_value),
            listing_exchange=fields.get("market") or None,
        ))

    if not positions:
        raise ValueError("No supported CIBC holdings rows were found.")
    _validate_holdings_totals(preamble, totals)
    return ParsedCibcHoldings(
        account_id, tax_type, report_date.date().isoformat(), report_date.isoformat(),
        float(fx) if fx is not None else None, positions,
    )


def _validate_holdings_totals(preamble, totals) -> None:
    for index, row in enumerate(preamble):
        headers = [cell.lower().removesuffix(" of securities") for cell in row]
        if not {"closing value", "book value"}.issubset(headers):
            continue
        closing_index = headers.index("closing value")
        book_index = headers.index("book value")
        checked = set()
        currency_index = next(
            (
                headers.index(label)
                for label in ("securities held in", "currency", "currency held in")
                if label in headers
            ),
            0,
        )
        for summary in preamble[index + 1:]:
            if not any(summary):
                if checked:
                    break
                continue
            currency = summary[currency_index].upper() if len(summary) > currency_index else ""
            if currency not in {"CAD", "USD"}:
                if checked:
                    break
                continue
            if len(summary) <= max(closing_index, book_index):
                raise ValueError(f"Incomplete CIBC {currency} holdings summary.")
            expected = [
                _holdings_number(summary[closing_index], "summary closing value"),
                _holdings_number(summary[book_index], "summary book value"),
            ]
            actual = totals.get(currency, (Decimal(0), Decimal(0)))
            if any(abs(value - total) > Decimal("0.01") for value, total in zip(expected, actual)):
                raise ValueError(f"CIBC {currency} holdings do not match the CSV summary totals.")
            checked.add(currency)
        if set(totals) - checked:
            raise ValueError("CIBC holdings summary is missing a currency subtotal.")
        return
