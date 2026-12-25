import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.repository.flex_positions import backfill_flex_open_positions


SCHEMA_VERSION = 15

TABLES = [
    "flex_open_position_members",
    "flex_open_position_snapshots",
    "cibc_market_marks",
    "market_data_eod",
    "market_data_gaps",
    "flex_statement_closes",
    "nav_summary",
    "daily_nav",
    "evidence_store",
    "cash_balances",
    "reconciliations",
    "ingestion_runs",
    "fx_rates",
    "prices",
    "position_values",
    "positions",
    "position_snapshots",
    "lots",
    "transactions",
    "instrument_aliases",
    "instruments",
    "accounts",
]

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    broker TEXT NOT NULL,
    external_id TEXT,
    label TEXT NOT NULL,
    tax_type TEXT NOT NULL DEFAULT 'UNKNOWN',
    base_currency TEXT NOT NULL DEFAULT 'CAD',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (broker, external_id)
);

CREATE TABLE IF NOT EXISTS instruments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT,
    name TEXT,
    asset_class TEXT NOT NULL,
    currency TEXT NOT NULL,
    conid TEXT,
    isin TEXT,
    figi TEXT,
    sector TEXT,
    industry TEXT,
    country TEXT,
    listing_exchange TEXT,
    market_cap REAL,
    underlying_instrument_id INTEGER REFERENCES instruments(id),
    attributes TEXT,
    ref_source TEXT,
    ref_as_of TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (symbol, currency, asset_class)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_instruments_conid
ON instruments(conid)
WHERE conid IS NOT NULL AND conid != '';

CREATE TABLE IF NOT EXISTS instrument_aliases (
    broker TEXT NOT NULL,
    broker_symbol TEXT NOT NULL,
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (broker, broker_symbol)
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_date TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id INTEGER REFERENCES instruments(id),
    txn_type TEXT NOT NULL,
    quantity REAL,
    price REAL,
    trade_cost REAL,
    commission REAL,
    amount REAL NOT NULL,
    currency TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT,
    content_hash TEXT,
    report_date TEXT,
    available_date TEXT,
    settle_date TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_external_id
ON transactions(source, external_id)
WHERE external_id IS NOT NULL AND external_id != '';

CREATE INDEX IF NOT EXISTS idx_transactions_account_date
ON transactions(account_id, txn_date, id);

CREATE TABLE IF NOT EXISTS lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    open_date TEXT NOT NULL,
    open_quantity REAL NOT NULL,
    remaining_qty REAL NOT NULL,
    cost_basis REAL NOT NULL,
    remaining_cost_basis REAL NOT NULL,
    cost_per_unit REAL NOT NULL,
    cost_currency TEXT NOT NULL,
    open_txn_id INTEGER REFERENCES transactions(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_lots_open
ON lots(account_id, instrument_id, open_date, id);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    quantity REAL NOT NULL,
    avg_cost REAL NOT NULL,
    cost_currency TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'derived_transactions',
    statement_generated_at TEXT,
    ingested_at TEXT,
    content_hash TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (snapshot_date, account_id, instrument_id)
);

CREATE INDEX IF NOT EXISTS idx_positions_latest
ON positions(account_id, instrument_id, snapshot_date, id);

CREATE TABLE IF NOT EXISTS prices (
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    as_of TEXT NOT NULL,
    price REAL NOT NULL,
    currency TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (instrument_id, as_of)
);

CREATE TABLE IF NOT EXISTS position_values (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    value_native REAL NOT NULL,
    value_base REAL NOT NULL,
    native_currency TEXT NOT NULL,
    fx_rate_to_base REAL,
    mark_price REAL,
    cost_basis_price REAL,
    book_value_native REAL,
    fifo_pnl_unrealized REAL,
    unrealized_capital_gains_pnl REAL,
    unrealized_fx_pnl REAL,
    quantity REAL NOT NULL,
    source TEXT NOT NULL,
    statement_generated_at TEXT,
    ingested_at TEXT,
    content_hash TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (snapshot_date, account_id, instrument_id)
);

CREATE INDEX IF NOT EXISTS idx_position_values_latest
ON position_values(account_id, instrument_id, snapshot_date, id);

CREATE TABLE IF NOT EXISTS fx_rates (
    pair TEXT NOT NULL,
    as_of TEXT NOT NULL,
    rate REAL NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (pair, as_of)
);

CREATE TABLE IF NOT EXISTS daily_nav (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    report_date TEXT NOT NULL,
    nav REAL NOT NULL,
    cash REAL,
    stock REAL,
    dividend_accruals REAL,
    interest_accruals REAL,
    currency TEXT NOT NULL,
    content_hash TEXT,
    ingested_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (account_id, report_date)
);

CREATE INDEX IF NOT EXISTS idx_daily_nav_account_date
ON daily_nav(account_id, report_date);

CREATE TABLE IF NOT EXISTS nav_summary (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    from_date TEXT NOT NULL,
    to_date TEXT NOT NULL,
    twr REAL,
    starting_value REAL,
    ending_value REAL,
    deposits_withdrawals REAL,
    dividends REAL,
    mtm REAL,
    interest REAL,
    realized REAL,
    change_in_unrealized REAL,
    change_in_dividend_accruals REAL,
    broker_fees REAL,
    forex_commissions REAL,
    fx_translation REAL,
    cost_adjustments REAL,
    currency TEXT NOT NULL,
    content_hash TEXT,
    ingested_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (account_id, to_date)
);

CREATE INDEX IF NOT EXISTS idx_nav_summary_account_date
ON nav_summary(account_id, to_date);

CREATE TABLE IF NOT EXISTS reconciliations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    broker_quantity REAL NOT NULL,
    derived_quantity REAL NOT NULL,
    difference REAL NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    statement_generated_at TEXT,
    ingested_at TEXT,
    content_hash TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS cash_balances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    currency TEXT NOT NULL,
    ending_cash REAL NOT NULL,
    deposits REAL NOT NULL DEFAULT 0,
    withdrawals REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    statement_generated_at TEXT,
    ingested_at TEXT,
    content_hash TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (snapshot_date, account_id, currency)
);

CREATE TABLE IF NOT EXISTS evidence_store (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_hash TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    ingest_kind TEXT NOT NULL,
    statement_to_date TEXT,
    statement_generated_at TEXT,
    pnl_ready INTEGER NOT NULL DEFAULT 1,
    pnl_message TEXT,
    pnl_warning TEXT,
    ingested_at TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    raw_size INTEGER NOT NULL,
    raw_xml_gzip BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS ingestion_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS market_data_eod (
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    date TEXT NOT NULL,
    yahoo_ticker TEXT NOT NULL,
    currency TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL NOT NULL CHECK(close > 0),
    adjusted_close REAL,
    volume REAL,
    split_ratio REAL,
    source TEXT NOT NULL DEFAULT 'yahoo',
    ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (instrument_id, date)
);

CREATE TABLE IF NOT EXISTS flex_statement_closes (
    source TEXT PRIMARY KEY,
    close_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flex_open_position_snapshots (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id),
    close_date TEXT NOT NULL,
    statement_generated_at TEXT,
    ingested_at TEXT NOT NULL,
    content_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flex_open_position_members (
    account_id INTEGER NOT NULL REFERENCES flex_open_position_snapshots(account_id),
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    quantity REAL NOT NULL,
    PRIMARY KEY (account_id, instrument_id)
);

CREATE TABLE IF NOT EXISTS market_data_gaps (
    instrument_id INTEGER PRIMARY KEY REFERENCES instruments(id),
    retry_from TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cibc_market_marks (
    seed_id INTEGER PRIMARY KEY REFERENCES position_values(id) ON DELETE CASCADE,
    alignment_date TEXT NOT NULL,
    bar_date TEXT,
    price REAL,
    fx_rate REAL,
    fx_source TEXT,
    status TEXT,
    ingested_at TEXT
);
"""


def connect(database_path: str, *, read_only: bool = False) -> sqlite3.Connection:
    path = Path(database_path)
    if read_only:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(database_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def read_snapshot(database_path: str) -> Iterator[sqlite3.Connection]:
    conn = connect(database_path, read_only=True)
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def get_schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _drop_app_tables(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = OFF")
    for table in TABLES:
        conn.execute("DROP TABLE IF EXISTS %s" % table)
    conn.execute("PRAGMA foreign_keys = ON")


def init_db(conn: sqlite3.Connection) -> None:
    version = get_schema_version(conn)
    if version == 8:
        _migrate_8_to_9(conn)
        _migrate_9_to_10(conn)
        _migrate_10_to_11(conn)
        _migrate_11_to_12(conn)
    elif version == 9:
        _migrate_9_to_10(conn)
        _migrate_10_to_11(conn)
        _migrate_11_to_12(conn)
    elif version == 10:
        _migrate_10_to_11(conn)
        _migrate_11_to_12(conn)
    elif version == 11:
        _migrate_11_to_12(conn)
    elif version not in (12, 13, 14, SCHEMA_VERSION):
        _drop_app_tables(conn)
    conn.executescript(SCHEMA)
    if version in (8, 9, 10, 11, 12):
        _migrate_12_to_13(conn)
    if 8 <= version <= 13:
        _migrate_13_to_14(conn)
    if 8 <= version <= 14:
        backfill_flex_open_positions(conn)
    conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
    conn.commit()


def _migrate_8_to_9(conn: sqlite3.Connection) -> None:
    existing = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(evidence_store)").fetchall()
    }
    columns = [
        ("pnl_ready", "INTEGER NOT NULL DEFAULT 1"),
        ("pnl_message", "TEXT"),
        ("pnl_warning", "TEXT"),
    ]
    for name, definition in columns:
        if name not in existing:
            conn.execute("ALTER TABLE evidence_store ADD COLUMN %s %s" % (name, definition))


def _migrate_9_to_10(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS daily_nav (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL REFERENCES accounts(id),
            report_date TEXT NOT NULL,
            nav REAL NOT NULL,
            cash REAL,
            stock REAL,
            dividend_accruals REAL,
            interest_accruals REAL,
            currency TEXT NOT NULL,
            content_hash TEXT,
            ingested_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (account_id, report_date)
        );

        CREATE INDEX IF NOT EXISTS idx_daily_nav_account_date
        ON daily_nav(account_id, report_date);

        CREATE TABLE IF NOT EXISTS nav_summary (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL REFERENCES accounts(id),
            from_date TEXT NOT NULL,
            to_date TEXT NOT NULL,
            twr REAL,
            starting_value REAL,
            ending_value REAL,
            deposits_withdrawals REAL,
            dividends REAL,
            mtm REAL,
            interest REAL,
            realized REAL,
            change_in_unrealized REAL,
            change_in_dividend_accruals REAL,
            broker_fees REAL,
            forex_commissions REAL,
            fx_translation REAL,
            cost_adjustments REAL,
            currency TEXT NOT NULL,
            content_hash TEXT,
            ingested_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (account_id, to_date)
        );

        CREATE INDEX IF NOT EXISTS idx_nav_summary_account_date
        ON nav_summary(account_id, to_date);
        """
    )


def _migrate_10_to_11(conn: sqlite3.Connection) -> None:
    existing = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(transactions)").fetchall()
    }
    for name in ("report_date", "available_date"):
        if name not in existing:
            conn.execute("ALTER TABLE transactions ADD COLUMN %s TEXT" % name)


def _migrate_11_to_12(conn: sqlite3.Connection) -> None:
    existing = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(transactions)").fetchall()
    }
    if "settle_date" not in existing:
        conn.execute("ALTER TABLE transactions ADD COLUMN settle_date TEXT")


def _migrate_12_to_13(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(position_values)")}
    if "book_value_native" not in columns:
        conn.execute("ALTER TABLE position_values ADD COLUMN book_value_native REAL")


def _migrate_13_to_14(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(instruments)")}
    if "listing_exchange" not in columns:
        conn.execute("ALTER TABLE instruments ADD COLUMN listing_exchange TEXT")
    conn.execute(
        """
        INSERT OR IGNORE INTO flex_statement_closes (source, close_date)
        SELECT source, MAX(statement_to_date) FROM evidence_store
        WHERE statement_to_date IS NOT NULL
        GROUP BY source
        """
    )


def reset_db(conn: sqlite3.Connection) -> None:
    _drop_app_tables(conn)
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
    conn.commit()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()
