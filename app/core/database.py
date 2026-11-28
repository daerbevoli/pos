"""
Database Setup & Session Management
Handles SQLite connection, table creation, and provides session access.
"""
import logging
import os
import sys
from datetime import UTC, datetime
from typing import NamedTuple

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.models.models import Base, Settings

logger = logging.getLogger(__name__)

# Store DB in user's app data folder (works on both Linux and Windows)
def get_db_path() -> str:
    if sys.platform == "win32":  # Windows
        base = os.environ.get("APPDATA", os.path.expanduser("~"))
    else:  # Linux / Mac
        base = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))

    app_dir = os.path.join(base, "SuperPOS")
    os.makedirs(app_dir, exist_ok=True)
    return os.path.join(app_dir, "superpos.db")


DB_PATH = get_db_path()
ENGINE = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False},
    echo=False  # Set True to log all SQL queries during development
)

# Enable WAL mode for better concurrent read performance
@event.listens_for(ENGINE, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()

# Every failed statement (constraint violation, locked DB, bad SQL...) passes
# through here, whichever service or screen issued it.
@event.listens_for(ENGINE, "handle_error")
def log_db_error(context):
    logger.error("DB error: %s | statement: %s", context.original_exception, context.statement)
    # Params can hold settings values (e.g. the ERP API key), so file-only.
    logger.debug("DB error params: %s", context.parameters)

SessionFactory = sessionmaker(bind=ENGINE, autoflush=True, autocommit=False)


def init_db():
    """Create all tables and seed default data if first run."""
    Base.metadata.create_all(ENGINE)
    _run_migrations()
    _seed_defaults()


class _ColumnMigration(NamedTuple):
    """One column that create_all() won't add to an already-existing table.
    `why` is kept right next to the column it explains instead of scattered
    in comments, as a lightweight in-code changelog of the schema."""
    table: str
    column: str
    sql_type: str
    why: str


# Every plain "add a column" migration, in the order they were introduced.
# Anything that renames/rebuilds a table or moves data between tables is a
# bigger step than one column — give it its own function, called from
# _run_migrations(), instead.
#
# The schema was reset to a clean baseline before the first shop went live;
# everything below was added after that baseline. The history of how the
# schema got to the baseline is in git.
_COLUMN_MIGRATIONS: list[_ColumnMigration] = [
    _ColumnMigration(
        "invoices", "payment_method", "VARCHAR(20)",
        why="Invoices snapshot how they were paid, so the reports' payment "
            "breakdown still works after a Z report purges their sale. NULL on "
            "older invoices — invoice_payment_breakdown() falls back to the sale.",
    ),
    _ColumnMigration(
        "invoices", "payment_breakdown", "TEXT",
        why="Per-method split of the invoice's payment (JSON), snapshotted "
            "alongside payment_method for the same reason.",
    ),
    _ColumnMigration(
        "invoices", "change_given", "FLOAT",
        why="payment_breakdown records what was tendered, so the reports take "
            "the change back off the invoice's cash/card totals — and after a Z "
            "report purges the sale, this snapshot is the only place it's kept. "
            "Backfilled from the sale where it still exists "
            "(_backfill_invoice_change).",
    ),
]


def _run_migrations():
    """Applies every schema change create_all() can't make to an
    already-existing table (it only creates missing tables, never alters
    existing ones). Each step here checks before acting, so this is safe
    to run unconditionally on every startup, including a brand new
    database with nothing to do."""
    with ENGINE.connect() as conn:
        for migration in _COLUMN_MIGRATIONS:
            _add_column_if_missing(conn, migration.table, migration.column, migration.sql_type)
        _backfill_invoice_change(conn)
        _drop_client_contact_unique_indexes(conn)
        _convert_timestamps_to_utc(conn)
        _rename_store_name_setting(conn)
        _drop_removed_columns(conn)


# PRAGMA user_version from which every stored timestamp is UTC. It lives in
# the database file's header, so it travels with the data: a backup taken
# before the switch restores with version 0 and is converted on the restart
# that follows the restore.
_UTC_TIMESTAMPS_VERSION = 1

# Every timestamp column as of the switch to UTC. Columns added later are
# UTC from the start and must NOT be listed here.
_LOCAL_TIMESTAMP_COLUMNS = (
    ("categories", "created_at"),
    ("products", "created_at"),
    ("products", "updated_at"),
    ("sales", "created_at"),
    ("sales", "updated_at"),
    ("stock_movements", "created_at"),
    ("z_reports", "period_start"),
    ("z_reports", "period_end"),
    ("z_reports", "created_at"),
    ("open_tickets", "updated_at"),
    ("invoices", "issued_at"),
    ("invoices", "sent_at"),
    ("shortcuts", "created_at"),
)

# How SQLAlchemy's SQLite DateTime writes a value; kept identical so
# converted rows look like ones written by UTCDateTime.
_SQLITE_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


def _convert_timestamps_to_utc(conn):
    """Timestamps used to be stored as naive local time; rewrites them as
    UTC (see UTCDateTime), reading each one in this PC's timezone. Runs once,
    in one transaction with the version bump, so a crash can't convert a
    value twice. A no-op on a new database except for setting the version.
    A time in the repeated hour when DST ends is ambiguous; it's taken as
    the first (summer-time) occurrence."""
    version = conn.exec_driver_sql("PRAGMA user_version").scalar()
    if version >= _UTC_TIMESTAMPS_VERSION:
        return
    converted = 0
    for table, column in _LOCAL_TIMESTAMP_COLUMNS:
        if column not in _table_columns(conn, table):
            continue
        rows = conn.exec_driver_sql(
            f"SELECT rowid, {column} FROM {table} WHERE {column} IS NOT NULL").fetchall()
        for rowid, value in rows:
            # A naive datetime's astimezone() reads it as local time.
            utc = datetime.fromisoformat(value).astimezone(UTC)
            conn.exec_driver_sql(
                f"UPDATE {table} SET {column} = ? WHERE rowid = ?",
                (utc.strftime(_SQLITE_DATETIME_FORMAT), rowid))
        converted += len(rows)
    conn.exec_driver_sql(f"PRAGMA user_version = {_UTC_TIMESTAMPS_VERSION}")
    conn.commit()
    if converted:
        logger.info("Converted %d stored timestamps from local time to UTC", converted)


# Unique indexes the baseline schema put on clients' address/phone/email/
# website. Only name and VAT number must be unique: two companies may share
# a building, a phone line or an accountant's email.
_DROPPED_CLIENT_INDEXES = (
    "ux_clients_address_active",
    "ux_clients_phone_active",
    "ux_clients_email_active",
    "ux_clients_website_active",
)


def _drop_client_contact_unique_indexes(conn):
    """Drops _DROPPED_CLIENT_INDEXES from databases created before; a no-op
    once they're gone (and on a new database, which never gets them)."""
    for name in _DROPPED_CLIENT_INDEXES:
        conn.exec_driver_sql(f"DROP INDEX IF EXISTS {name}")
    conn.commit()


# Columns removed from the models. Dropped, not just left unused, when
# NOT NULL without a default: inserts that no longer name them would fail.
_DROPPED_COLUMNS = (
    ("sales", "total_amount"),     # always equal to final_amount
    ("invoices", "total_amount"),  # copied from sales.total_amount
)


def _drop_removed_columns(conn):
    """Drops _DROPPED_COLUMNS from databases created before; a no-op once
    they're gone (and on a new database, which never gets them)."""
    for table, column in _DROPPED_COLUMNS:
        if column in _table_columns(conn, table):
            conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
    conn.commit()


def _backfill_invoice_change(conn):
    """Copies change_given onto invoices issued before the column existed
    whose sale hasn't been purged yet. Only fills NULLs, so it's a no-op once
    done; an invoice whose sale is gone stays NULL (counted as no change)."""
    if "change_given" not in _table_columns(conn, "invoices"):
        return
    conn.exec_driver_sql(
        "UPDATE invoices SET change_given = "
        "(SELECT sales.change_given FROM sales WHERE sales.id = invoices.sale_id) "
        "WHERE change_given IS NULL AND sale_id IS NOT NULL"
    )
    conn.commit()


def _rename_store_name_setting(conn):
    """The store_name setting became company_name (the legal name) when the
    trade name, printed on receipts, got its own setting. Keeps the value."""
    if not _table_columns(conn, "settings"):
        return
    if conn.exec_driver_sql("SELECT 1 FROM settings WHERE key = 'company_name'").first() is not None:
        return
    conn.exec_driver_sql(
        "UPDATE settings SET key = 'company_name', description = 'Legal company name' "
        "WHERE key = 'store_name'"
    )
    conn.commit()


def _table_columns(conn, table: str) -> set[str]:
    """Column names of `table`, or an empty set if it doesn't exist yet —
    create_all() will have created it fresh, with every current column, so
    there's nothing to migrate."""
    return {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}


def _add_column_if_missing(conn, table: str, column: str, sql_type: str):
    cols = _table_columns(conn, table)
    if cols and column not in cols:
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
        conn.commit()


def get_session() -> Session:
    """Get a new database session. Always close it when done."""
    return SessionFactory()


def _seed_defaults():
    """Insert default settings on first run."""
    with SessionFactory() as session:
        # Default settings
        defaults = [
            ("company_name", "My Supermarket", "Legal company name"),
            ("trade_name", "", "Store name printed on receipts without a logo (company name if empty)"),
            ("store_address", "", "Store address for receipts"),
            ("store_phone", "", "Store phone number"),
            ("currency_symbol", "€", "Currency symbol"),
            ("receipt_footer", "Thank you for shopping with us!", "Receipt footer text"),
            ("receipt_printer_vendor_id", "", "USB vendor ID for receipt printer"),
            ("receipt_printer_product_id", "", "USB product ID for receipt printer"),
            ("label_printer_vendor_id", "", "USB vendor ID for label printer"),
            ("label_printer_product_id", "", "USB product ID for label printer"),
            ("erp_url", "", "Odoo base URL, e.g. https://mycompany.odoo.com"),
            ("erp_db", "", "Odoo database name"),
            ("erp_api_key", "", "Odoo API key used for invoice export"),
        ]
        for key, value, desc in defaults:
            exists = session.query(Settings).filter_by(key=key).first()
            if not exists:
                session.add(Settings(key=key, value=value, description=desc))

        session.commit()
