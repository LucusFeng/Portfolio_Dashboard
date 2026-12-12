import sqlite3
from typing import Iterable, Optional

from app.models import MarketDataBar


def store_bars(conn: sqlite3.Connection, bars: Iterable[MarketDataBar]) -> int:
    cursor = conn.executemany(
        """
        INSERT INTO market_data_eod (
            instrument_id, date, yahoo_ticker, currency, open, high, low, close,
            adjusted_close, volume, split_ratio
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(instrument_id, date) DO NOTHING
        """,
        (
            (bar.instrument_id, bar.date, bar.yahoo_ticker, bar.currency, bar.open,
             bar.high, bar.low, bar.close, bar.adjusted_close, bar.volume, bar.split_ratio)
            for bar in bars
        ),
    )
    return cursor.rowcount


def get_eod(conn, instrument_id: int, date: str, currency: str, *, asof: bool = False):
    comparison = "<=" if asof else "="
    return conn.execute(
        f"""
        SELECT * FROM market_data_eod
        WHERE instrument_id = ? AND date {comparison} ? AND currency = ?
        ORDER BY date DESC LIMIT 1
        """,
        (instrument_id, date, currency),
    ).fetchone()


def market_dates(conn, instrument_id: int, currency: str, start: str, end: str):
    return {
        row["date"] for row in conn.execute(
            """
            SELECT date FROM market_data_eod
            WHERE instrument_id = ? AND currency = ? AND date BETWEEN ? AND ?
            """,
            (instrument_id, currency, start, end),
        )
    }


def market_cursor(conn, instrument_id: int, currency: str):
    return conn.execute(
        """
        SELECT MAX(date) AS latest,
               (SELECT retry_from FROM market_data_gaps WHERE instrument_id = ?) AS retry_from
        FROM market_data_eod WHERE instrument_id = ? AND currency = ?
        """,
        (instrument_id, instrument_id, currency),
    ).fetchone()


def set_market_gap(conn, instrument_id: int, retry_from: Optional[str]) -> None:
    if retry_from is None:
        conn.execute("DELETE FROM market_data_gaps WHERE instrument_id = ?", (instrument_id,))
    else:
        conn.execute(
            """
            INSERT INTO market_data_gaps (instrument_id, retry_from) VALUES (?, ?)
            ON CONFLICT(instrument_id) DO UPDATE SET retry_from = excluded.retry_from
            """,
            (instrument_id, retry_from),
        )


def record_flex_close(conn, source: str, close_date: str) -> None:
    conn.execute(
        """
        INSERT INTO flex_statement_closes (source, close_date) VALUES (?, ?)
        ON CONFLICT(source) DO UPDATE SET close_date = MAX(close_date, excluded.close_date)
        """,
        (source, close_date),
    )


def flex_close_dates(conn):
    return dict(conn.execute("SELECT source, close_date FROM flex_statement_closes"))


def cibc_seed_rows(conn, seed_source: str):
    return conn.execute(
        """
        SELECT pv.id, pv.instrument_id, pv.snapshot_date, pv.native_currency, pv.fx_rate_to_base,
               m.bar_date, m.price, m.alignment_date, i.symbol, i.listing_exchange
        FROM position_values pv
        JOIN accounts a ON a.id = pv.account_id
        JOIN instruments i ON i.id = pv.instrument_id
        LEFT JOIN cibc_market_marks m ON m.seed_id = pv.id
        WHERE pv.source = ? AND a.broker = 'CIBC'
        ORDER BY pv.id
        """,
        (seed_source,),
    ).fetchall()


def aligned_flex_fx(conn, date: str) -> Optional[float]:
    row = conn.execute(
        """
        SELECT pv.fx_rate_to_base FROM position_values pv
        JOIN accounts a ON a.id = pv.account_id
        WHERE a.broker = 'IBKR' AND a.base_currency = 'CAD'
          AND pv.snapshot_date = ? AND pv.native_currency = 'USD'
          AND pv.fx_rate_to_base > 0
        ORDER BY pv.statement_generated_at DESC, pv.id DESC
        LIMIT 1
        """,
        (date,),
    ).fetchone()
    return row["fx_rate_to_base"] if row else None


def has_split(conn, instrument_id: int, currency: str, start: str, end: str) -> bool:
    return conn.execute(
        """
        SELECT 1 FROM market_data_eod
        WHERE instrument_id = ? AND currency = ? AND date BETWEEN ? AND ?
          AND split_ratio > 0 AND split_ratio != 1
        LIMIT 1
        """,
        (instrument_id, currency, start, end),
    ).fetchone() is not None


def accept_cibc_mark(conn, seed_id, alignment_date, bar, fx_rate, fx_source):
    conn.execute(
        """
        INSERT INTO cibc_market_marks (seed_id, alignment_date, bar_date, price, fx_rate,
                                      fx_source, ingested_at)
        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(seed_id) DO UPDATE SET
            alignment_date = excluded.alignment_date, bar_date = excluded.bar_date,
            price = excluded.price, fx_rate = excluded.fx_rate, fx_source = excluded.fx_source,
            status = NULL, ingested_at = excluded.ingested_at
        WHERE excluded.alignment_date >= cibc_market_marks.alignment_date
        """,
        (seed_id, alignment_date, bar["date"], bar["close"], fx_rate, fx_source),
    )


def flag_cibc_mark(conn, seed_id, alignment_date, status):
    conn.execute(
        """
        INSERT INTO cibc_market_marks (seed_id, alignment_date, status)
        VALUES (?, ?, ?)
        ON CONFLICT(seed_id) DO UPDATE SET status = excluded.status
        WHERE excluded.alignment_date >= cibc_market_marks.alignment_date
        """,
        (seed_id, alignment_date, status),
    )
