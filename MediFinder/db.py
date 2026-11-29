"""Dual SQLite3 (WAL + busy_timeout) / PostgreSQL database adapter, schema migrations, and concurrency locks."""

from contextlib import contextmanager
import os
import re
import sqlite3
import threading

from flask import current_app, g, has_app_context

from MediFinder.config import DEFAULT_DB_PATH

_initialized_dbs = set()
_schema_lock = threading.Lock()
_app_ref = None


def bind_app(flask_app):
    """Bind the primary Flask application instance for out-of-context calls (e.g. CLI & test setUp)."""
    global _app_ref
    _app_ref = flask_app
    flask_app.teardown_appcontext(close_db_connection)


def _active_config():
    if has_app_context():
        return current_app.config
    if _app_ref is not None:
        return _app_ref.config
    return {}


def _normalize_digits(phone):
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) > 10 and digits.startswith("91"):
        return digits[-10:]
    return digits


def format_fallback_pickup_code(res_id):
    return f"MF-{1000 + (int(res_id) * 7919) % 9000}"


class DictRow(dict):
    """Row supporting both dict key lookup (`row['id']`) and positional indexing (`row[0]`)."""

    def __init__(self, columns, values):
        super().__init__(zip(columns, values))
        self._values = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


def _translate_sql_for_postgres(sql):
    translated = sql.replace("?", "%s")
    translated = translated.replace("datetime('now', '+2 hours')", "(CURRENT_TIMESTAMP + INTERVAL '2 hours')")
    translated = translated.replace("datetime(created_at, '+2 hours')", "(created_at + INTERVAL '2 hours')")
    translated = translated.replace("datetime('now')", "CURRENT_TIMESTAMP")
    translated = re.sub(r"datetime\(([^)]+)\)", r"\1", translated)
    translated = re.sub(r"\bMAX\s*\(\s*0\s*,", "GREATEST(0,", translated)
    return translated


class PostgresCursorWrapper:
    def __init__(self, raw_cursor):
        self._cur = raw_cursor
        self.lastrowid = None

    def execute(self, sql, params=()):
        pg_sql = _translate_sql_for_postgres(sql)
        is_insert = pg_sql.lstrip().upper().startswith("INSERT ") and "RETURNING " not in pg_sql.upper()
        if is_insert:
            pg_sql = pg_sql.rstrip().rstrip(";") + " RETURNING id"
        self._cur.execute(pg_sql, tuple(params) if params else ())
        if is_insert:
            row = self._cur.fetchone()
            if row is not None:
                self.lastrowid = row[0] if not isinstance(row, dict) else row.get("id")
        return self

    def fetchone(self):
        row = self._cur.fetchone()
        if row is None:
            return None
        cols = [d[0] for d in (self._cur.description or [])]
        return DictRow(cols, row)

    def fetchall(self):
        rows = self._cur.fetchall()
        cols = [d[0] for d in (self._cur.description or [])]
        return [DictRow(cols, r) for r in rows]


class PostgresConnectionWrapper:
    is_postgres = True

    def __init__(self, raw_conn):
        self._conn = raw_conn

    def cursor(self):
        return PostgresCursorWrapper(self._conn.cursor())

    def execute(self, sql, params=()):
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self._conn.commit()
        else:
            self._conn.rollback()
        return False


def get_active_postgres_url():
    cfg = _active_config()
    if cfg.get("TESTING") and not cfg.get("POSTGRES_URL"):
        return None
    url = (
        cfg.get("POSTGRES_URL")
        or os.environ.get("SUPABASE_DB_URL")
        or os.environ.get("MEDIFINDER_POSTGRES_URL")
        or os.environ.get("DATABASE_URL")
        or ""
    ).strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url if url.startswith("postgresql://") else None


def _connect_postgres(pg_url):
    try:
        import psycopg  # type: ignore
        raw = psycopg.connect(pg_url, connect_timeout=10)
        return PostgresConnectionWrapper(raw)
    except ImportError:
        import psycopg2  # type: ignore
        raw = psycopg2.connect(pg_url, connect_timeout=10)
        return PostgresConnectionWrapper(raw)


def _connect_sqlite(db_path):
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    if db_path != ":memory:":
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        except sqlite3.OperationalError:
            pass
    return conn


@contextmanager
def atomic_write_transaction(db):
    """Acquire an immediate write lock (SQLite BEGIN IMMEDIATE / Postgres row lock safe) with automatic rollback."""
    is_pg = getattr(db, "is_postgres", False)
    if not is_pg:
        if getattr(db, "in_transaction", False):
            db.commit()
        db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise


def ensure_postgres_schema(conn):
    conn.execute("""
    CREATE TABLE IF NOT EXISTS shops (
        id SERIAL PRIMARY KEY,
        name TEXT UNIQUE NOT NULL,
        city TEXT DEFAULT '',
        password TEXT NOT NULL,
        lat DOUBLE PRECISION,
        lng DOUBLE PRECISION,
        status TEXT DEFAULT 'Pending',
        license_number TEXT,
        license_image TEXT,
        gst_certificate TEXT,
        shop_photo TEXT,
        phone TEXT DEFAULT '',
        opening_hours TEXT DEFAULT '',
        address TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS inventory (
        id SERIAL PRIMARY KEY,
        shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
        med_name TEXT NOT NULL,
        salt_composition TEXT DEFAULT '',
        price DOUBLE PRECISION DEFAULT 0.0,
        stock_quantity INTEGER DEFAULT 0,
        dosage TEXT DEFAULT '',
        rx_required INTEGER DEFAULT 0,
        expiry_date TEXT DEFAULT ''
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS reservations (
        id SERIAL PRIMARY KEY,
        inventory_id INTEGER NOT NULL REFERENCES inventory(id) ON DELETE CASCADE,
        customer_phone TEXT NOT NULL,
        customer_phone_norm TEXT DEFAULT '',
        customer_name TEXT DEFAULT '',
        quantity INTEGER DEFAULT 1,
        status TEXT DEFAULT 'Pending',
        pickup_code TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP
    )
    """)
    conn.execute("ALTER TABLE reservations ADD COLUMN IF NOT EXISTS customer_phone_norm TEXT DEFAULT ''")
    conn.execute("""
    CREATE TABLE IF NOT EXISTS medicine_catalog (
        id SERIAL PRIMARY KEY,
        med_name TEXT NOT NULL,
        manufacturer TEXT DEFAULT '',
        salt_composition TEXT DEFAULT '',
        pack_size TEXT DEFAULT '',
        mrp DOUBLE PRECISION DEFAULT 0.0,
        is_generic INTEGER DEFAULT 0,
        rx_required INTEGER DEFAULT 0,
        source TEXT DEFAULT ''
    )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_shops_status ON shops(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_shop_id ON inventory(shop_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_med_name ON inventory(med_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_salt ON inventory(salt_composition)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_inv_status ON reservations(inventory_id, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_phone_status ON reservations(customer_phone, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_phone_norm ON reservations(customer_phone_norm, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_pickup_code ON reservations(pickup_code)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_med_name ON medicine_catalog(med_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_salt ON medicine_catalog(salt_composition)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_generic ON medicine_catalog(is_generic)")
    conn.commit()


def ensure_schema(conn):
    conn.execute("""
    CREATE TABLE IF NOT EXISTS shops (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        city TEXT,
        password TEXT NOT NULL,
        lat REAL,
        lng REAL,
        status TEXT DEFAULT 'Pending',
        license_number TEXT,
        license_image TEXT,
        gst_certificate TEXT,
        shop_photo TEXT,
        phone TEXT DEFAULT '',
        opening_hours TEXT DEFAULT '',
        address TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    conn.execute("""
    CREATE TABLE IF NOT EXISTS inventory (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        shop_id INTEGER NOT NULL,
        med_name TEXT NOT NULL,
        salt_composition TEXT DEFAULT '',
        price REAL DEFAULT 0.0,
        stock_quantity INTEGER DEFAULT 0,
        dosage TEXT DEFAULT '',
        rx_required INTEGER DEFAULT 0,
        expiry_date TEXT DEFAULT '',
        FOREIGN KEY (shop_id) REFERENCES shops(id) ON DELETE CASCADE
    )
    """)

    conn.execute("""
    CREATE TABLE IF NOT EXISTS reservations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        inventory_id INTEGER NOT NULL,
        customer_phone TEXT NOT NULL,
        customer_phone_norm TEXT DEFAULT '',
        customer_name TEXT DEFAULT '',
        quantity INTEGER DEFAULT 1,
        status TEXT DEFAULT 'Pending',
        pickup_code TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP,
        FOREIGN KEY (inventory_id) REFERENCES inventory(id) ON DELETE CASCADE
    )
    """)

    shop_cols = {row[1] for row in conn.execute("PRAGMA table_info(shops)").fetchall()}
    for col_name, col_def in (
        ("phone", "TEXT DEFAULT ''"),
        ("opening_hours", "TEXT DEFAULT ''"),
        ("address", "TEXT DEFAULT ''"),
        ("created_at", "TIMESTAMP"),
    ):
        if col_name not in shop_cols:
            conn.execute(f"ALTER TABLE shops ADD COLUMN {col_name} {col_def}")

    inv_cols = {row[1] for row in conn.execute("PRAGMA table_info(inventory)").fetchall()}
    for col_name, col_def in (
        ("salt_composition", "TEXT DEFAULT ''"),
        ("price", "REAL DEFAULT 0.0"),
        ("stock_quantity", "INTEGER DEFAULT 0"),
        ("dosage", "TEXT DEFAULT ''"),
        ("rx_required", "INTEGER DEFAULT 0"),
        ("expiry_date", "TEXT DEFAULT ''"),
    ):
        if col_name not in inv_cols:
            conn.execute(f"ALTER TABLE inventory ADD COLUMN {col_name} {col_def}")

    res_cols = {row[1] for row in conn.execute("PRAGMA table_info(reservations)").fetchall()}
    for col_name, col_def in (
        ("customer_phone_norm", "TEXT DEFAULT ''"),
        ("customer_name", "TEXT DEFAULT ''"),
        ("quantity", "INTEGER DEFAULT 1"),
        ("status", "TEXT DEFAULT 'Pending'"),
        ("pickup_code", "TEXT DEFAULT ''"),
        ("created_at", "TIMESTAMP"),
        ("expires_at", "TIMESTAMP"),
    ):
        if col_name not in res_cols:
            conn.execute(f"ALTER TABLE reservations ADD COLUMN {col_name} {col_def}")

    conn.execute("UPDATE reservations SET status = 'Pending' WHERE status IS NULL OR TRIM(status) = ''")
    conn.execute("UPDATE reservations SET quantity = 1 WHERE quantity IS NULL OR quantity < 1")
    conn.execute("""
        UPDATE reservations
        SET expires_at = datetime(COALESCE(created_at, CURRENT_TIMESTAMP), '+2 hours')
        WHERE expires_at IS NULL AND status = 'Pending'
    """)

    missing_meta = conn.execute(
        "SELECT id, customer_phone, pickup_code, customer_phone_norm FROM reservations "
        "WHERE pickup_code IS NULL OR TRIM(pickup_code) = '' "
        "   OR customer_phone_norm IS NULL OR TRIM(customer_phone_norm) = ''"
    ).fetchall()
    for row in missing_meta:
        code = (row["pickup_code"] or "").strip() or format_fallback_pickup_code(row["id"])
        norm_p = _normalize_digits(row["customer_phone"])
        conn.execute(
            "UPDATE reservations SET pickup_code = ?, customer_phone_norm = ? WHERE id = ?",
            (code, norm_p, row["id"]),
        )

    conn.execute("CREATE INDEX IF NOT EXISTS idx_shops_status ON shops(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_shop_id ON inventory(shop_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_med_name ON inventory(med_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_salt ON inventory(salt_composition)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_inv_status ON reservations(inventory_id, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_phone_status ON reservations(customer_phone, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_phone_norm ON reservations(customer_phone_norm, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_pickup_code ON reservations(pickup_code)")

    conn.execute("""
    CREATE TABLE IF NOT EXISTS medicine_catalog (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        med_name TEXT NOT NULL,
        manufacturer TEXT DEFAULT '',
        salt_composition TEXT DEFAULT '',
        pack_size TEXT DEFAULT '',
        mrp REAL DEFAULT 0.0,
        is_generic INTEGER DEFAULT 0,
        rx_required INTEGER DEFAULT 0,
        source TEXT DEFAULT ''
    )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_med_name ON medicine_catalog(med_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_salt ON medicine_catalog(salt_composition)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_generic ON medicine_catalog(is_generic)")
    conn.commit()


def get_db_identity():
    pg_url = get_active_postgres_url()
    if pg_url:
        return f"pg:{pg_url}"
    cfg = _active_config()
    return f"sqlite:{cfg.get('DATABASE') or DEFAULT_DB_PATH}"


def get_db():
    pg_url = get_active_postgres_url()
    if pg_url:
        if has_app_context():
            conn = getattr(g, "_database", None)
            if conn is None or getattr(g, "_database_key", None) != pg_url:
                if conn is not None:
                    conn.close()
                conn = _connect_postgres(pg_url)
                with _schema_lock:
                    if pg_url not in _initialized_dbs:
                        ensure_postgres_schema(conn)
                        _initialized_dbs.add(pg_url)
                g._database = conn
                g._database_key = pg_url
            return conn
        conn = _connect_postgres(pg_url)
        with _schema_lock:
            if pg_url not in _initialized_dbs:
                ensure_postgres_schema(conn)
                _initialized_dbs.add(pg_url)
        return conn

    cfg = _active_config()
    db_path = cfg.get("DATABASE") or DEFAULT_DB_PATH
    if has_app_context():
        conn = getattr(g, "_database", None)
        if conn is None or getattr(g, "_database_path", None) != db_path:
            if conn is not None:
                conn.close()
            conn = _connect_sqlite(db_path)
            with _schema_lock:
                if db_path not in _initialized_dbs:
                    ensure_schema(conn)
                    _initialized_dbs.add(db_path)
            g._database = conn
            g._database_path = db_path
        return conn

    conn = _connect_sqlite(db_path)
    with _schema_lock:
        if db_path not in _initialized_dbs:
            ensure_schema(conn)
            _initialized_dbs.add(db_path)
    return conn


def close_db_connection(_exception):
    conn = getattr(g, "_database", None)
    if conn is not None:
        conn.close()
        g._database = None


def init_db():
    pg_url = get_active_postgres_url()
    if pg_url:
        with _connect_postgres(pg_url) as conn:
            ensure_postgres_schema(conn)
        with _schema_lock:
            _initialized_dbs.add(pg_url)
        return
    cfg = _active_config()
    db_path = cfg.get("DATABASE") or DEFAULT_DB_PATH
    conn = _connect_sqlite(db_path)
    try:
        ensure_schema(conn)
    finally:
        conn.close()
    with _schema_lock:
        _initialized_dbs.add(db_path)
