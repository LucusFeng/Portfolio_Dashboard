import sqlite3
from typing import Collection, Iterable, Optional

from app.models import ParsedCibcHoldings, ParsedInstrument, ParsedPositionValue
from app.repository.instruments import upsert_account, upsert_alias, upsert_instrument


CIBC_HOLDINGS_SOURCE = "cibc_csv_holdings"


def upsert_position_values(
    conn: sqlite3.Connection,
    parsed_values: Iterable[ParsedPositionValue],
    snapshot_date: str,
    source: str,
    statement_generated_at: Optional[str] = None,
    ingested_at: Optional[str] = None,
    content_hash: Optional[str] = None,
    *,
    broker: str = "IBKR",
    tax_type: str = "UNKNOWN",
    flex_open_accounts: Optional[Collection[str]] = None,
) -> int:
    count = 0
    for value in parsed_values:
        account_id = upsert_account(conn, broker, value.account_external_id, value.account_label, tax_type)
        instrument_id = upsert_instrument(
            conn,
            ParsedInstrument(
                asset_class=value.asset_class,
                symbol=value.symbol,
                name=value.name,
                currency=value.currency,
                conid=value.conid,
                listing_exchange=value.listing_exchange,
            ),
            prefer_existing_name=source == CIBC_HOLDINGS_SOURCE,
        )
        upsert_alias(conn, broker, value.symbol, instrument_id)
        cursor = conn.execute(
            """
            INSERT INTO position_values
                (snapshot_date, account_id, instrument_id, value_native, value_base,
                 native_currency, fx_rate_to_base, mark_price, cost_basis_price, book_value_native,
                 fifo_pnl_unrealized, unrealized_capital_gains_pnl, unrealized_fx_pnl,
                 quantity, source, statement_generated_at, ingested_at, content_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(snapshot_date, account_id, instrument_id) DO UPDATE SET
                value_native = excluded.value_native,
                value_base = excluded.value_base,
                native_currency = excluded.native_currency,
                fx_rate_to_base = excluded.fx_rate_to_base,
                mark_price = excluded.mark_price,
                cost_basis_price = excluded.cost_basis_price,
                book_value_native = excluded.book_value_native,
                fifo_pnl_unrealized = excluded.fifo_pnl_unrealized,
                unrealized_capital_gains_pnl = excluded.unrealized_capital_gains_pnl,
                unrealized_fx_pnl = excluded.unrealized_fx_pnl,
                quantity = excluded.quantity,
                source = excluded.source,
                statement_generated_at = excluded.statement_generated_at,
                ingested_at = excluded.ingested_at,
                content_hash = excluded.content_hash
            WHERE NOT EXISTS (
                SELECT 1 FROM flex_open_position_snapshots fs
                WHERE fs.account_id = position_values.account_id AND fs.close_date = position_values.snapshot_date
                  AND (NOT ? OR COALESCE(excluded.statement_generated_at, '') < COALESCE(fs.statement_generated_at, ''))
            )
            """,
            (
                snapshot_date,
                account_id,
                instrument_id,
                value.value_native,
                value.value_base,
                value.currency,
                value.fx_rate_to_base,
                value.mark_price,
                value.cost_basis_price,
                value.book_value_native,
                value.fifo_pnl_unrealized,
                value.unrealized_capital_gains_pnl,
                value.unrealized_fx_pnl,
                value.quantity,
                source,
                statement_generated_at,
                ingested_at,
                content_hash,
                flex_open_accounts is None or value.account_external_id in flex_open_accounts,
            ),
        )
        count += cursor.rowcount
    return count


def replace_cibc_holdings(conn: sqlite3.Connection, snapshot: ParsedCibcHoldings, ingested_at: str) -> int:
    account_id = upsert_account(
        conn, "CIBC", snapshot.account_external_id, f"CIBC {snapshot.tax_type}", snapshot.tax_type,
    )
    latest = conn.execute(
        """
        SELECT snapshot_date, statement_generated_at
        FROM position_values
        WHERE account_id = ? AND source = ?
        ORDER BY snapshot_date DESC, statement_generated_at DESC
        LIMIT 1
        """,
        (account_id, CIBC_HOLDINGS_SOURCE),
    ).fetchone()
    if latest and (snapshot.snapshot_date, snapshot.reported_at) < (
        latest["snapshot_date"], latest["statement_generated_at"] or "",
    ):
        raise ValueError("CIBC holdings upload is older than the current report.")
    # The uploaded file describes the whole account, including any removed positions.
    conn.execute(
        "DELETE FROM position_values WHERE account_id = ? AND source = ?",
        (account_id, CIBC_HOLDINGS_SOURCE),
    )
    return upsert_position_values(
        conn, snapshot.positions, snapshot.snapshot_date, CIBC_HOLDINGS_SOURCE,
        statement_generated_at=snapshot.reported_at, ingested_at=ingested_at,
        broker="CIBC", tax_type=snapshot.tax_type,
    )


def latest_position_values(conn: sqlite3.Connection):
    return conn.execute(
        """
        WITH latest_date AS (
            SELECT account_id, instrument_id, MAX(snapshot_date) AS snapshot_date
            FROM position_values
            GROUP BY account_id, instrument_id
        )
        SELECT
            a.label AS account_label,
            i.id AS instrument_id,
            i.symbol,
            i.name,
            i.asset_class,
            pv.native_currency,
            pv.value_native,
            pv.value_base,
            pv.fx_rate_to_base,
            pv.mark_price,
            pv.cost_basis_price,
            pv.fifo_pnl_unrealized,
            pv.unrealized_capital_gains_pnl,
            pv.unrealized_fx_pnl,
            pv.quantity,
            pv.source
        FROM position_values pv
        JOIN latest_date d
          ON d.account_id = pv.account_id
         AND d.instrument_id = pv.instrument_id
         AND d.snapshot_date = pv.snapshot_date
        JOIN accounts a ON a.id = pv.account_id
        JOIN instruments i ON i.id = pv.instrument_id
        ORDER BY a.label, i.symbol
        """
    ).fetchall()
