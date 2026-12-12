import gzip
import sqlite3
from xml.etree.ElementTree import ParseError

from app.ingestion.ibkr_flex import parse_flex_open_position_sets
from app.models import ParsedInstrument
from app.repository.instruments import upsert_instrument


def store_flex_open_positions(conn, accounts, close_date, generated_at, ingested_at, content_hash):
    for external_id, positions in accounts.items():
        conn.execute(
            """
            INSERT INTO accounts (broker, external_id, label) VALUES ('IBKR', ?, ?)
            ON CONFLICT(broker, external_id) DO NOTHING
            """,
            (external_id, external_id),
        )
        account_id = conn.execute(
            "SELECT id FROM accounts WHERE broker = 'IBKR' AND external_id = ?", (external_id,),
        ).fetchone()["id"]
        result = conn.execute(
            """
            INSERT INTO flex_open_position_snapshots
                (account_id, close_date, statement_generated_at, ingested_at, content_hash)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                close_date = excluded.close_date, statement_generated_at = excluded.statement_generated_at,
                ingested_at = excluded.ingested_at, content_hash = excluded.content_hash
            WHERE (excluded.close_date, COALESCE(excluded.statement_generated_at, ''), excluded.ingested_at)
               >= (close_date, COALESCE(statement_generated_at, ''), ingested_at)
            """,
            (account_id, close_date, generated_at, ingested_at, content_hash),
        )
        if result.rowcount == 0:
            continue
        conn.execute("DELETE FROM flex_open_position_members WHERE account_id = ?", (account_id,))
        for position in positions:
            instrument = conn.execute(
                """
                SELECT id FROM instruments WHERE conid = ?
                   OR (symbol = ? AND currency = ? AND asset_class = ?)
                ORDER BY CASE WHEN conid = ? THEN 0 ELSE 1 END LIMIT 1
                """,
                (position.conid, position.symbol, position.currency, position.asset_class, position.conid),
            ).fetchone()
            instrument_id = instrument["id"] if instrument else upsert_instrument(
                conn, ParsedInstrument(
                    position.asset_class, position.symbol, position.name,
                    position.currency, position.conid,
                ),
            )
            conn.execute(
                """
                INSERT INTO flex_open_position_members (account_id, instrument_id, quantity)
                VALUES (?, ?, ?) ON CONFLICT(account_id, instrument_id) DO UPDATE SET
                    quantity = excluded.quantity
                """,
                (account_id, instrument_id, position.quantity),
            )


def backfill_flex_open_positions(conn: sqlite3.Connection) -> None:
    remaining = {
        row["external_id"] for row in conn.execute(
            "SELECT external_id FROM accounts WHERE broker = 'IBKR' AND external_id IS NOT NULL"
        )
    }
    if not remaining:
        return
    for row in conn.execute(
        """
        SELECT statement_to_date, statement_generated_at, ingested_at, content_hash, raw_xml_gzip
        FROM evidence_store WHERE statement_to_date IS NOT NULL
        ORDER BY statement_to_date DESC, statement_generated_at DESC, ingested_at DESC, id DESC
        """
    ):
        try:
            positions = parse_flex_open_position_sets(gzip.decompress(row["raw_xml_gzip"]).decode())
        except (OSError, EOFError, ValueError, ParseError):
            continue
        found = remaining.intersection(positions)
        if found:
            store_flex_open_positions(
                conn, {account: positions[account] for account in found}, row["statement_to_date"],
                row["statement_generated_at"], row["ingested_at"], row["content_hash"],
            )
            remaining.difference_update(found)
        if not remaining:
            break
