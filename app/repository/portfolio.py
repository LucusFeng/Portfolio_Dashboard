import sqlite3

from app.repository.position_values import CIBC_HOLDINGS_SOURCE


def latest_position_marks(conn: sqlite3.Connection):
    return conn.execute(
        """
        WITH latest_date AS (
            SELECT account_id, instrument_id, MAX(snapshot_date) AS snapshot_date
            FROM positions
            GROUP BY account_id, instrument_id
        ),
        latest_position AS (
            SELECT pos.*
            FROM positions pos
            JOIN latest_date d
              ON d.account_id = pos.account_id
             AND d.instrument_id = pos.instrument_id
             AND d.snapshot_date = pos.snapshot_date
        ),
        eligible_value AS (
            SELECT pv.*
            FROM position_values pv
            LEFT JOIN flex_open_position_snapshots fs ON fs.account_id = pv.account_id
            LEFT JOIN flex_open_position_members fm
              ON fm.account_id = pv.account_id AND fm.instrument_id = pv.instrument_id
            WHERE fs.account_id IS NULL OR (
                  fm.instrument_id IS NOT NULL AND pv.snapshot_date = fs.close_date
                  AND pv.content_hash = fs.content_hash
            )
        ),
        current_value AS (
            SELECT * FROM (
                SELECT pv.*, ROW_NUMBER() OVER (
                    PARTITION BY account_id, instrument_id ORDER BY snapshot_date DESC
                ) AS rank
                FROM eligible_value pv
            )
            WHERE rank = 1 AND ABS(quantity) > 1e-9
        ),
        unmarked_ibkr AS (
            SELECT fm.account_id, fm.instrument_id, fm.quantity, fs.close_date AS snapshot_date,
                   fs.statement_generated_at, fs.ingested_at, fs.content_hash
            FROM flex_open_position_members fm
            JOIN flex_open_position_snapshots fs ON fs.account_id = fm.account_id
            UNION ALL
            SELECT pos.account_id, pos.instrument_id, pos.quantity, pos.snapshot_date,
                   pos.statement_generated_at, pos.ingested_at, pos.content_hash
            FROM latest_position pos
            JOIN accounts a ON a.id = pos.account_id AND a.broker = 'IBKR'
            WHERE NOT EXISTS (
                SELECT 1 FROM flex_open_position_snapshots fs WHERE fs.account_id = pos.account_id
            )
              AND EXISTS (
                SELECT 1 FROM lots l WHERE l.account_id = pos.account_id
                  AND l.instrument_id = pos.instrument_id AND l.remaining_qty > 1e-9
            )
        ),
        lot_cost AS (
            SELECT account_id, instrument_id,
                   SUM(remaining_qty) AS lot_quantity,
                   SUM(remaining_cost_basis) AS cost_basis,
                   SUM(remaining_cost_basis) / NULLIF(SUM(remaining_qty), 0) AS avg_cost,
                   cost_currency
            FROM lots
            GROUP BY account_id, instrument_id, cost_currency
        ),
        latest_price AS (
            SELECT p.instrument_id, p.price, p.currency, p.as_of
            FROM prices p
            JOIN (
                SELECT instrument_id, MAX(as_of) AS as_of
                FROM prices
                GROUP BY instrument_id
            ) latest
              ON latest.instrument_id = p.instrument_id
             AND latest.as_of = p.as_of
        )
        SELECT
            a.id AS account_id,
            a.label AS account_label,
            a.broker AS account_broker,
            i.id AS instrument_id,
            i.symbol,
            i.name,
            i.asset_class,
            i.currency AS instrument_currency,
            pv.quantity,
            pos.quantity AS derived_quantity,
            CASE WHEN pv.source = :cibc_seed THEN pv.cost_basis_price ELSE lc.avg_cost END AS avg_cost,
            CASE WHEN pv.source = :cibc_seed THEN pv.book_value_native ELSE lc.cost_basis END AS cost_basis,
            lc.cost_currency,
            COALESCE(
                pv.mark_price,
                CASE
                    WHEN ABS(pv.quantity) > 1e-9 THEN pv.value_native / pv.quantity
                    ELSE NULL
                END
            ) AS price,
            pv.native_currency AS price_currency,
            pv.value_native AS flex_value_native,
            pv.value_base AS flex_value_base,
            pv.fifo_pnl_unrealized AS flex_unrealized_pnl_cad,
            pv.native_currency AS flex_native_currency,
            pv.snapshot_date,
            pv.statement_generated_at,
            pv.ingested_at,
            ev.pnl_ready,
            ev.pnl_message,
            ev.pnl_warning,
            CASE WHEN pv.source = :cibc_seed THEN 'CIBC' ELSE 'IBKR Flex' END AS value_source,
            pv.fx_rate_to_base AS position_fx_rate,
            i.listing_exchange,
            m.bar_date AS market_bar_date,
            m.price AS market_price,
            m.fx_rate AS market_fx_rate,
            m.fx_source AS market_fx_source,
            m.status AS market_status
        FROM current_value pv
        JOIN accounts a ON a.id = pv.account_id
        JOIN instruments i ON i.id = pv.instrument_id
        LEFT JOIN evidence_store ev ON ev.content_hash = pv.content_hash
        LEFT JOIN cibc_market_marks m ON m.seed_id = pv.id AND pv.source = :cibc_seed
        LEFT JOIN latest_position pos
          ON pos.account_id = pv.account_id
         AND pos.instrument_id = pv.instrument_id
        LEFT JOIN lot_cost lc
          ON lc.account_id = pv.account_id
         AND lc.instrument_id = pv.instrument_id
         AND pv.source != :cibc_seed

        UNION ALL

        SELECT
            a.id AS account_id,
            a.label AS account_label,
            a.broker AS account_broker,
            i.id AS instrument_id,
            i.symbol,
            i.name,
            i.asset_class,
            i.currency AS instrument_currency,
            pos.quantity,
            pos.quantity AS derived_quantity,
            pos.avg_cost,
            lc.cost_basis,
            pos.cost_currency,
            pr.price,
            pr.currency AS price_currency,
            NULL AS flex_value_native,
            NULL AS flex_value_base,
            NULL AS flex_unrealized_pnl_cad,
            NULL AS flex_native_currency,
            pos.snapshot_date,
            pos.statement_generated_at,
            pos.ingested_at,
            NULL AS pnl_ready,
            NULL AS pnl_message,
            NULL AS pnl_warning,
            'Price' AS value_source,
            NULL AS position_fx_rate,
            i.listing_exchange, NULL, NULL, NULL, NULL, NULL
        FROM latest_position pos
        JOIN accounts a ON a.id = pos.account_id
        JOIN instruments i ON i.id = pos.instrument_id
        LEFT JOIN latest_price pr ON pr.instrument_id = i.id
        LEFT JOIN lot_cost lc
          ON lc.account_id = pos.account_id
         AND lc.instrument_id = pos.instrument_id
        WHERE a.broker != 'IBKR'
          AND EXISTS (
              SELECT 1 FROM lots l WHERE l.account_id = pos.account_id
                AND l.instrument_id = pos.instrument_id AND l.remaining_qty > 1e-9
          )
          AND NOT EXISTS (
              SELECT 1 FROM position_values seed
              WHERE seed.account_id = pos.account_id AND seed.source = :cibc_seed
          )

        UNION ALL

        SELECT
            a.id AS account_id,
            a.label AS account_label,
            a.broker AS account_broker,
            i.id AS instrument_id,
            i.symbol,
            i.name,
            i.asset_class,
            i.currency AS instrument_currency,
            pos.quantity,
            lc.lot_quantity AS derived_quantity,
            lc.avg_cost,
            lc.cost_basis,
            lc.cost_currency,
            NULL AS price,
            NULL AS price_currency,
            NULL AS flex_value_native,
            NULL AS flex_value_base,
            NULL AS flex_unrealized_pnl_cad,
            NULL AS flex_native_currency,
            pos.snapshot_date,
            pos.statement_generated_at,
            pos.ingested_at,
            ev.pnl_ready,
            ev.pnl_message,
            ev.pnl_warning,
            'IBKR Flex' AS value_source,
            NULL AS position_fx_rate,
            i.listing_exchange, NULL, NULL, NULL, NULL, NULL
        FROM unmarked_ibkr pos
        JOIN accounts a ON a.id = pos.account_id
        JOIN instruments i ON i.id = pos.instrument_id
        LEFT JOIN evidence_store ev ON ev.content_hash = pos.content_hash
        LEFT JOIN current_value pv
          ON pv.account_id = pos.account_id
         AND pv.instrument_id = pos.instrument_id
        LEFT JOIN lot_cost lc
          ON lc.account_id = pos.account_id
         AND lc.instrument_id = pos.instrument_id
        WHERE a.broker = 'IBKR'
          AND pv.id IS NULL

        ORDER BY account_label, symbol
        """,
        {"cibc_seed": CIBC_HOLDINGS_SOURCE},
    ).fetchall()


def open_lot_marks(conn: sqlite3.Connection):
    return conn.execute(
        """
        WITH latest_price AS (
            SELECT p.instrument_id, p.price, p.currency, p.as_of
            FROM prices p
            JOIN (
                SELECT instrument_id, MAX(as_of) AS as_of
                FROM prices
                GROUP BY instrument_id
            ) latest
              ON latest.instrument_id = p.instrument_id
             AND latest.as_of = p.as_of
        )
        SELECT
            a.id AS account_id,
            a.label AS account_label,
            i.symbol,
            i.name,
            i.asset_class,
            l.open_date,
            l.open_quantity,
            l.remaining_qty,
            l.cost_basis,
            l.remaining_cost_basis,
            l.cost_per_unit,
            l.cost_currency,
            COALESCE(
                pv.mark_price,
                CASE
                    WHEN pv.value_native IS NOT NULL AND ABS(pv.quantity) > 1e-9
                    THEN pv.value_native / pv.quantity
                    ELSE pr.price
                END
            ) AS price,
            COALESCE(pv.native_currency, pr.currency) AS price_currency
        FROM lots l
        JOIN accounts a ON a.id = l.account_id
        JOIN instruments i ON i.id = l.instrument_id
        LEFT JOIN latest_price pr ON pr.instrument_id = i.id
        LEFT JOIN flex_open_position_snapshots fs ON fs.account_id = l.account_id
        LEFT JOIN position_values pv ON pv.id = (
            SELECT v.id FROM position_values v
            WHERE v.account_id = l.account_id AND v.instrument_id = l.instrument_id
              AND (fs.account_id IS NULL OR (
                  v.snapshot_date = fs.close_date AND v.content_hash = fs.content_hash
              ))
            ORDER BY v.snapshot_date DESC LIMIT 1
        )
        LEFT JOIN flex_open_position_members fm
          ON fm.account_id = l.account_id AND fm.instrument_id = l.instrument_id
        WHERE l.remaining_qty > 1e-9
          AND (fs.account_id IS NULL OR fm.instrument_id IS NOT NULL)
          AND NOT EXISTS (
              SELECT 1 FROM position_values seed
              WHERE seed.account_id = l.account_id AND seed.source = :cibc_seed
          )
        ORDER BY a.label, i.symbol, l.open_date, l.id
        """,
        {"cibc_seed": CIBC_HOLDINGS_SOURCE},
    ).fetchall()


def contribution_events(conn: sqlite3.Connection):
    # Wealth-reference rows use when cash became available; TWR date semantics stay separate.
    return conn.execute(
        """
        SELECT
            COALESCE(t.available_date, t.report_date, t.settle_date, t.txn_date) AS contribution_date,
            t.currency,
            SUM(t.amount) AS amount
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        WHERE t.txn_type IN ('DEPOSIT', 'WITHDRAWAL') AND a.broker = 'IBKR'
        GROUP BY contribution_date, t.currency
        ORDER BY contribution_date, t.currency
        """
    ).fetchall()


def contribution_cashflows_by_account(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT
            t.account_id,
            a.label AS account_label,
            t.currency,
            SUM(t.amount) AS amount
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        WHERE t.txn_type IN ('DEPOSIT', 'WITHDRAWAL') AND a.broker = 'IBKR'
        GROUP BY t.account_id, a.label, t.currency
        ORDER BY a.label, t.currency
        """
    ).fetchall()


def contribution_cashflows(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT txn_date, currency, SUM(amount) AS amount
        FROM transactions
        WHERE txn_type IN ('DEPOSIT', 'WITHDRAWAL')
        GROUP BY txn_date, currency
        ORDER BY txn_date
        """
    ).fetchall()


def latest_reconciliation_warnings(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT a.label AS account_label, i.symbol, r.broker_quantity,
               r.derived_quantity, r.difference, r.status
        FROM reconciliations r
        JOIN accounts a ON a.id = r.account_id
        JOIN instruments i ON i.id = r.instrument_id
        LEFT JOIN flex_open_position_snapshots fs ON fs.account_id = r.account_id
        LEFT JOIN flex_open_position_members fm
          ON fm.account_id = r.account_id AND fm.instrument_id = r.instrument_id
        WHERE r.status != 'ok'
          AND (fs.account_id IS NULL OR (
              fm.instrument_id IS NOT NULL AND r.snapshot_date = fs.close_date
              AND r.content_hash = fs.content_hash
          ))
        ORDER BY r.created_at DESC, a.label, i.symbol
        LIMIT 20
        """
    ).fetchall()
