import csv
import gzip
import hmac
import io
import json
import math
import os
import random
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse
from xml.sax.saxutils import escape as xml_escape

from flask import (
    Flask,
    Response,
    g,
    has_app_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = (
    os.environ.get("SECRET_KEY")
    or os.environ.get("FLASK_SECRET_KEY")
    or "medfinder_secure_production_key_2026"
)

UPLOAD_FOLDER = os.path.join(app.root_path, "static", "uploads")
DEFAULT_DB_PATH = os.environ.get("MEDIFINDER_DB_PATH") or os.path.join(app.root_path, "database.db")

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["DATABASE"] = DEFAULT_DB_PATH
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["MAX_ACTIVE_HOLDS_PER_PHONE"] = int(os.environ.get("MAX_ACTIVE_HOLDS_PER_PHONE", "5"))
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif", "pdf"}

ADMIN_USERNAME = os.environ.get("ADMIN_USER") or os.environ.get("MEDIFINDER_ADMIN_USERNAME") or "admin"
ADMIN_PASSWORD_HASH = generate_password_hash(
    os.environ.get("ADMIN_PASS") or os.environ.get("MEDIFINDER_ADMIN_PASSWORD") or "admin123"
)

IST_OFFSET = timezone(timedelta(hours=5, minutes=30))

SCHEDULE_H_SALT_KEYWORDS = {
    "azithromycin",
    "amoxicillin",
    "clavulanic",
    "ciprofloxacin",
    "ofloxacin",
    "cefixime",
    "cefuroxime",
    "cephalexin",
    "doxycycline",
    "metronidazole",
    "linezolid",
    "gliclazide",
    "metformin",
    "glimepiride",
    "sitagliptin",
    "vildagliptin",
    "dapagliflozin",
    "empagliflozin",
    "insulin",
    "amlodipine",
    "telmisartan",
    "losartan",
    "olmesartan",
    "atenolol",
    "metoprolol",
    "bisoprolol",
    "atorvastatin",
    "rosuvastatin",
    "clopidogrel",
    "warfarin",
    "apixaban",
    "rivaroxaban",
    "alprazolam",
    "clonazepam",
    "lorazepam",
    "zolpidem",
    "escitalopram",
    "sertraline",
    "prednisolone",
    "methylprednisolone",
    "dexamethasone",
    "montelukast",
    "levocetirizine",
    "pantoprazole",
    "rabeprazole",
    "esomeprazole",
    "ondansetron",
    "thyroxine",
    "levothyroxine",
    "tramadol",
}

SALT_SYNONYMS = {
    "acetaminophen": "paracetamol",
    "pcm": "paracetamol",
    "acetylsalicylic acid": "aspirin",
    "asa": "aspirin",
    "amoxycillin": "amoxicillin",
    "clavulanate": "clavulanic acid",
    "potassium clavulanate": "clavulanic acid",
}

INTERACTION_RULES = [
    (
        {"aspirin"},
        {"ibuprofen", "diclofenac", "naproxen", "aceclofenac", "ketorolac", "mefenamic acid"},
        "High",
        "Combining Aspirin with an NSAID painkiller increases stomach bleeding risk and can reduce Aspirin's heart-protective effect.",
    ),
    (
        {"aspirin", "clopidogrel"},
        {"warfarin", "apixaban", "rivaroxaban", "dabigatran"},
        "High",
        "Combining antiplatelets (Aspirin/Clopidogrel) with anticoagulants significantly elevates bleeding risk. Confirm with your physician.",
    ),
    (
        {"ibuprofen", "diclofenac", "naproxen", "aceclofenac"},
        {"ibuprofen", "diclofenac", "naproxen", "aceclofenac", "ketorolac"},
        "High",
        "Taking two NSAID anti-inflammatory painkillers together increases gastric ulcer and kidney injury risk without extra pain relief.",
    ),
    (
        {"azithromycin", "ciprofloxacin", "ofloxacin"},
        {"ondansetron", "domperidone"},
        "Moderate",
        "Macrolide/fluoroquinolone antibiotics combined with Ondansetron or Domperidone may prolong heart QT rhythm in susceptible patients.",
    ),
    (
        {"gliclazide", "glimepiride", "metformin"},
        {"ciprofloxacin", "ofloxacin", "levofloxacin"},
        "Moderate",
        "Fluoroquinolone antibiotics taken alongside diabetes medicines can cause sudden blood-sugar swings (hypoglycemia or hyperglycemia).",
    ),
    (
        {"cetirizine", "levocetirizine", "chlorpheniramine"},
        {"alprazolam", "clonazepam", "zolpidem", "tramadol"},
        "Moderate",
        "Combining antihistamines with sedatives or opioid analgesics increases drowsiness and slows alertness. Avoid driving.",
    ),
    (
        {"pantoprazole", "omeprazole", "rabeprazole", "esomeprazole"},
        {"cefixime", "cefuroxime", "iron", "ferrous ascorbate", "ketoconazole"},
        "Low",
        "Acid-suppressing PPIs (e.g. Pantoprazole) can alter stomach-acid absorption of certain oral iron supplements and antifungals.",
    ),
]

_initialized_dbs = set()


# --- DUAL DATABASE ADAPTER (SQLITE DEFAULT + OPTIONAL POSTGRESQL / SUPABASE) --- #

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
    if app.config.get("TESTING") and not app.config.get("POSTGRES_URL"):
        return None
    url = (
        app.config.get("POSTGRES_URL")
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
        raw = psycopg.connect(pg_url)
        return PostgresConnectionWrapper(raw)
    except ImportError:
        import psycopg2  # type: ignore
        raw = psycopg2.connect(pg_url)
        return PostgresConnectionWrapper(raw)


def _connect_sqlite(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def ensure_postgres_schema(conn):
    conn.execute("""
    CREATE TABLE IF NOT EXISTS shops (
        id SERIAL PRIMARY KEY,
        name TEXT NOT NULL,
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
        customer_name TEXT DEFAULT '',
        quantity INTEGER DEFAULT 1,
        status TEXT DEFAULT 'Pending',
        pickup_code TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP
    )
    """)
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
    for col_name, col_def in [
        ("phone", "TEXT DEFAULT ''"),
        ("opening_hours", "TEXT DEFAULT ''"),
        ("address", "TEXT DEFAULT ''"),
        ("created_at", "TIMESTAMP"),
    ]:
        if col_name not in shop_cols:
            conn.execute(f"ALTER TABLE shops ADD COLUMN {col_name} {col_def}")

    inv_cols = {row[1] for row in conn.execute("PRAGMA table_info(inventory)").fetchall()}
    for col_name, col_def in [
        ("salt_composition", "TEXT DEFAULT ''"),
        ("price", "REAL DEFAULT 0.0"),
        ("stock_quantity", "INTEGER DEFAULT 0"),
        ("dosage", "TEXT DEFAULT ''"),
        ("rx_required", "INTEGER DEFAULT 0"),
        ("expiry_date", "TEXT DEFAULT ''"),
    ]:
        if col_name not in inv_cols:
            conn.execute(f"ALTER TABLE inventory ADD COLUMN {col_name} {col_def}")

    res_cols = {row[1] for row in conn.execute("PRAGMA table_info(reservations)").fetchall()}
    for col_name, col_def in [
        ("customer_name", "TEXT DEFAULT ''"),
        ("quantity", "INTEGER DEFAULT 1"),
        ("status", "TEXT DEFAULT 'Pending'"),
        ("pickup_code", "TEXT DEFAULT ''"),
        ("created_at", "TIMESTAMP"),
        ("expires_at", "TIMESTAMP"),
    ]:
        if col_name not in res_cols:
            conn.execute(f"ALTER TABLE reservations ADD COLUMN {col_name} {col_def}")

    conn.execute("""
        UPDATE reservations
        SET status = 'Pending'
        WHERE status IS NULL OR TRIM(status) = ''
    """)
    conn.execute("""
        UPDATE reservations
        SET quantity = 1
        WHERE quantity IS NULL OR quantity < 1
    """)
    conn.execute("""
        UPDATE reservations
        SET expires_at = datetime(COALESCE(created_at, CURRENT_TIMESTAMP), '+2 hours')
        WHERE expires_at IS NULL AND status = 'Pending'
    """)

    # Backfill pickup codes on any existing Pending reservations missing one
    missing_codes = conn.execute(
        "SELECT id FROM reservations WHERE pickup_code IS NULL OR TRIM(pickup_code) = ''"
    ).fetchall()
    for row in missing_codes:
        conn.execute(
            "UPDATE reservations SET pickup_code = ? WHERE id = ?",
            (f"MF-{1000 + (int(row['id']) * 7919) % 9000}", row["id"]),
        )

    conn.execute("CREATE INDEX IF NOT EXISTS idx_shops_status ON shops(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_shop_id ON inventory(shop_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_med_name ON inventory(med_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_salt ON inventory(salt_composition)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_inv_status ON reservations(inventory_id, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reservations_phone_status ON reservations(customer_phone, status)")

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


def get_db():
    pg_url = get_active_postgres_url()
    if pg_url:
        if has_app_context():
            conn = getattr(g, "_database", None)
            if conn is None or getattr(g, "_database_key", None) != pg_url:
                if conn is not None:
                    conn.close()
                conn = _connect_postgres(pg_url)
                if pg_url not in _initialized_dbs:
                    ensure_postgres_schema(conn)
                    _initialized_dbs.add(pg_url)
                g._database = conn
                g._database_key = pg_url
            return conn
        conn = _connect_postgres(pg_url)
        if pg_url not in _initialized_dbs:
            ensure_postgres_schema(conn)
            _initialized_dbs.add(pg_url)
        return conn

    db_path = app.config.get("DATABASE") or DEFAULT_DB_PATH
    if has_app_context():
        conn = getattr(g, "_database", None)
        if conn is None or getattr(g, "_database_path", None) != db_path:
            if conn is not None:
                conn.close()
            conn = _connect_sqlite(db_path)
            if db_path not in _initialized_dbs:
                ensure_schema(conn)
                _initialized_dbs.add(db_path)
            g._database = conn
            g._database_path = db_path
        return conn

    conn = _connect_sqlite(db_path)
    if db_path not in _initialized_dbs:
        ensure_schema(conn)
        _initialized_dbs.add(db_path)
    return conn


@app.teardown_appcontext
def close_db_connection(_exception):
    conn = getattr(g, "_database", None)
    if conn is not None:
        conn.close()
        g._database = None


# --- CSRF & SAME-ORIGIN PROTECTION --- #

def get_csrf_token():
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_hex(16)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = get_csrf_token


SINGLE_HOP_TRAILING_SLASH_PATHS = {
    "/pharmacies",
    "/medicines",
    "/about",
    "/login",
    "/register",
    "/admin",
}

COMPRESSIBLE_MIMETYPES = {
    "text/html",
    "text/css",
    "text/plain",
    "text/javascript",
    "application/javascript",
    "application/json",
    "application/xml",
    "text/xml",
    "image/svg+xml",
    "application/manifest+json",
}


def slugify_text(value):
    cleaned = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return cleaned or "item"


def salt_slug(salt_text):
    primary = (salt_text or "").split("+")[0].split("(")[0].strip()
    primary = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|iu|%)\b", "", primary, flags=re.IGNORECASE).strip()
    return slugify_text(primary or salt_text)


def shop_canonical_path(shop_id, shop_name):
    return f"/pharmacy/{int(shop_id)}-{slugify_text(shop_name)}"


def get_base_url():
    configured = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or request.host or "localhost").split(",")[0].strip()
    return f"{proto}://{host}"


def build_canonical_url(path=None):
    target_path = path if path is not None else (request.path or "/")
    if target_path != "/" and target_path.endswith("/"):
        target_path = target_path.rstrip("/")
    return f"{get_base_url()}{target_path}"


def json_ld_dumps(payload):
    return json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")


@app.context_processor
def inject_seo_globals():
    return {
        "base_url": get_base_url(),
        "canonical_url": build_canonical_url(),
        "google_site_verification": os.environ.get("GOOGLE_SITE_VERIFICATION", "").strip(),
        "json_ld_dumps": json_ld_dumps,
        "slugify_text": slugify_text,
        "salt_slug": salt_slug,
        "shop_canonical_path": shop_canonical_path,
    }


@app.before_request
def enforce_request_integrity():
    if request.method in ("GET", "HEAD"):
        req_path = request.path or "/"
        # Single-hop 301 canonicalization (zero redirect chains)
        if req_path in ("/index.html", "/home", "/index.htm"):
            kept = {k: v for k, v in request.args.items() if k in ("q", "city") and v}
            dest = f"/?{urlencode(kept)}" if kept else "/"
            return redirect(dest, code=301)
        if req_path != "/" and req_path.endswith("/"):
            trimmed = req_path.rstrip("/")
            if trimmed in SINGLE_HOP_TRAILING_SLASH_PATHS:
                return redirect(trimmed, code=301)
            if trimmed.startswith("/salt/"):
                raw_salt = trimmed[len("/salt/"):]
                return redirect(f"/salt/{slugify_text(raw_salt)}", code=301)
            if trimmed.startswith("/pharmacy/"):
                raw_shop = trimmed[len("/pharmacy/"):]
                m = re.match(r"^(\d+)", raw_shop)
                if m:
                    sid = int(m.group(1))
                    row = get_db().execute("SELECT name, status FROM shops WHERE id = ?", (sid,)).fetchone()
                    if row and row["status"] == "Verified":
                        return redirect(shop_canonical_path(sid, row["name"]), code=301)
                return redirect(trimmed, code=301)
        return None

    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None

    # 1. Reject cross-origin state-mutating requests when Origin header mismatches Host
    origin = request.headers.get("Origin", "").strip()
    if origin:
        parsed_origin = urlparse(origin)
        req_host = (request.host or "").split(",")[0].strip()
        if parsed_origin.netloc and req_host and parsed_origin.netloc.lower() != req_host.lower():
            if request.path.startswith("/api/"):
                return jsonify({"success": False, "error": "Cross-origin request blocked."}), 403
            return Response("Forbidden: Cross-origin request blocked.", status=403)

    # 2. Validate explicit CSRF token when provided via form or X-CSRF-Token header
    submitted_token = (
        request.headers.get("X-CSRF-Token")
        or request.form.get("_csrf_token")
        or ""
    ).strip()
    expected_token = session.get("_csrf_token", "")
    if submitted_token and expected_token and not hmac.compare_digest(submitted_token, expected_token):
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "Invalid or expired security token. Please refresh."}), 403
        return Response("Forbidden: Invalid CSRF token.", status=403)

    return None


@app.after_request
def apply_iframe_and_freshness_headers(response):
    """Ensure Arena's proxied HTTPS preview iframe receives fresh responses, working cookies, and fast gzip delivery."""
    if request.is_secure or request.headers.get("X-Forwarded-Proto", "").startswith("https"):
        cookies = response.headers.getlist("Set-Cookie")
        if cookies:
            response.headers.pop("Set-Cookie", None)
            for cookie in cookies:
                if "SameSite=" in cookie:
                    cookie = (
                        cookie.replace("SameSite=Lax", "SameSite=None")
                        .replace("SameSite=Strict", "SameSite=None")
                    )
                else:
                    cookie = f"{cookie}; SameSite=None"
                if "; Secure" not in cookie:
                    cookie = f"{cookie}; Secure"
                response.headers.add("Set-Cookie", cookie)

    # Never emit accidental X-Robots-Tag noindex headers
    if "noindex" in (response.headers.get("X-Robots-Tag") or "").lower():
        response.headers.pop("X-Robots-Tag", None)

    path = request.path or "/"
    if path.startswith(("/static/images/", "/static/icons/", "/static/vendor/")):
        response.headers["Cache-Control"] = "public, max-age=604800"
    elif (
        path.startswith("/api/")
        or path.startswith("/static/js/")
        or path.startswith("/static/css/")
        or response.mimetype == "text/html"
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"

    # Gzip compression for fast <2s page & asset transfer
    accept_enc = request.headers.get("Accept-Encoding", "")
    if (
        "gzip" in accept_enc.lower()
        and response.status_code in (200, 404)
        and "Content-Encoding" not in response.headers
        and (response.mimetype or "") in COMPRESSIBLE_MIMETYPES
        and request.method != "HEAD"
    ):
        if response.direct_passthrough:
            response.make_sequence()
        raw_body = response.get_data()
        if len(raw_body) >= 512:
            compressed = gzip.compress(raw_body, compresslevel=5)
            if len(compressed) < len(raw_body):
                response.set_data(compressed)
                response.headers["Content-Encoding"] = "gzip"
                response.headers["Content-Length"] = str(len(compressed))
                vary = response.headers.get("Vary", "")
                if "Accept-Encoding" not in vary:
                    response.headers["Vary"] = f"{vary}, Accept-Encoding".strip(", ")

    return response


def init_db():
    pg_url = get_active_postgres_url()
    if pg_url:
        with _connect_postgres(pg_url) as conn:
            ensure_postgres_schema(conn)
        _initialized_dbs.add(pg_url)
        return
    db_path = app.config.get("DATABASE") or DEFAULT_DB_PATH
    with _connect_sqlite(db_path) as conn:
        ensure_schema(conn)
    _initialized_dbs.add(db_path)


init_db()


# --- CLINICAL, TIME, & PHONE HELPERS --- #

def normalize_phone_digits(phone):
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) > 10 and digits.startswith("91"):
        return digits[-10:]
    return digits


def generate_pickup_code(db):
    for _ in range(12):
        candidate = f"MF-{random.randint(1000, 9999)}"
        clash = db.execute(
            "SELECT id FROM reservations WHERE pickup_code = ? AND status = 'Pending'",
            (candidate,),
        ).fetchone()
        if not clash:
            return candidate
    return f"MF-{random.randint(1000, 9999)}"


def infer_rx_required(med_name, salt_composition, explicit_flag=0):
    try:
        if int(explicit_flag or 0) == 1:
            return True
    except (TypeError, ValueError):
        pass
    haystack = f"{med_name or ''} {salt_composition or ''}".lower()
    for kw in SCHEDULE_H_SALT_KEYWORDS:
        if kw in haystack:
            return True
    return False


def is_batch_expired(expiry_date_str):
    raw = str(expiry_date_str or "").strip()
    if not raw:
        return False
    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw < today_iso
    if re.match(r"^\d{4}-\d{2}$", raw):
        return raw < today_iso[:7]
    return False


def _parse_clock_minutes(token):
    m = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*$", token.strip(), re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    meridiem = (m.group(3) or "").lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return None


def evaluate_shop_open_status(opening_hours, now_ist=None):
    """Return (is_24x7, is_open_now) for a pharmacy opening_hours string."""
    raw = str(opening_hours or "").strip()
    if not raw:
        return False, False

    lower = raw.lower()
    if any(tag in lower for tag in ("24x7", "24/7", "24*7", "24 hours", "24 hrs", "always open")):
        return True, True
    if "closed" in lower and "-" not in lower:
        return False, False

    parts = re.split(r"\s*(?:-|–|—|to)\s*", raw, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) == 2:
        start_m = _parse_clock_minutes(parts[0])
        end_m = _parse_clock_minutes(parts[1])
        if start_m is not None and end_m is not None:
            current = now_ist or datetime.now(IST_OFFSET)
            cur_m = current.hour * 60 + current.minute
            if start_m <= end_m:
                return False, (start_m <= cur_m <= end_m)
            return False, (cur_m >= start_m or cur_m <= end_m)

    return False, True


def extract_normalized_salts(med_name="", salt_composition=""):
    source = str(salt_composition or "").strip()
    if not source:
        # Infer common salt if user only entered a well-known brand/generic word
        lower_name = str(med_name or "").lower()
        for candidate in list(SCHEDULE_H_SALT_KEYWORDS) + ["paracetamol", "aspirin", "ibuprofen", "diclofenac", "cetirizine"]:
            if candidate in lower_name:
                source = candidate
                break
        if "dolo" in lower_name or "crocin" in lower_name or "calpol" in lower_name or "pcm" in lower_name:
            source = "paracetamol"
        elif "ecosprin" in lower_name:
            source = "aspirin"
        elif "augmentin" in lower_name:
            source = "amoxicillin + clavulanic acid"

    tokens = re.split(r"\s*(?:\+|/|&|,|\band\b)\s*", source.lower())
    salts = []
    for tok in tokens:
        cleaned = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|iu|%)\b", "", tok)
        cleaned = re.sub(r"\([^)]*\)", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-_")
        if not cleaned:
            continue
        canonical = SALT_SYNONYMS.get(cleaned, cleaned)
        if canonical and canonical not in salts:
            salts.append(canonical)
    return salts


def analyze_medication_safety(med_items):
    """
    Inspect a list of medicines [{'med_name': ..., 'salt_composition': ...}] for:
      1) Duplicate active salts across distinct brands/entries
      2) Clinically significant drug-class interactions
    """
    normalized_entries = []
    for raw in med_items or []:
        if isinstance(raw, str):
            med_name = raw.strip()
            salt_comp = ""
        elif isinstance(raw, dict):
            med_name = str(raw.get("med_name") or raw.get("name") or "").strip()
            salt_comp = str(raw.get("salt_composition") or raw.get("salt") or "").strip()
        else:
            continue
        if not med_name and not salt_comp:
            continue
        salts = extract_normalized_salts(med_name, salt_comp)
        normalized_entries.append({
            "med_name": med_name or salt_comp.title(),
            "salt_composition": salt_comp,
            "salts": salts,
        })

    warnings = []
    salt_to_meds = {}
    for entry in normalized_entries:
        for salt in entry["salts"]:
            salt_to_meds.setdefault(salt, [])
            if entry["med_name"] not in salt_to_meds[salt]:
                salt_to_meds[salt].append(entry["med_name"])

    for salt, meds in salt_to_meds.items():
        if len(meds) >= 2:
            extra_note = (
                " Combining multiple Paracetamol brands risks accidental liver overdose (max adult daily limit: 4,000 mg)."
                if salt == "paracetamol"
                else " Taking duplicate medicines with the same active ingredient risks accidental double-dosing."
            )
            warnings.append({
                "type": "duplicate_salt",
                "severity": "High",
                "salt": salt.title(),
                "medicines": meds,
                "message": f"Duplicate Active Salt ({salt.title()}): present in {', '.join(meds)}.{extra_note}",
            })

    seen_rule_keys = set()
    for i in range(len(normalized_entries)):
        for j in range(i + 1, len(normalized_entries)):
            a = normalized_entries[i]
            b = normalized_entries[j]
            salts_a = set(a["salts"])
            salts_b = set(b["salts"])
            for group_1, group_2, severity, advice in INTERACTION_RULES:
                matched = (bool(salts_a & group_1) and bool(salts_b & group_2)) or (
                    bool(salts_a & group_2) and bool(salts_b & group_1)
                )
                if not matched:
                    continue
                # Skip self-duplicate rule if it's literally the exact same single salt already flagged above
                if group_1 == group_2 and (salts_a & group_1) == (salts_b & group_2):
                    continue
                pair_names = sorted([a["med_name"], b["med_name"]])
                rule_key = (tuple(pair_names), advice)
                if rule_key not in seen_rule_keys:
                    seen_rule_keys.add(rule_key)
                    warnings.append({
                        "type": "interaction",
                        "severity": severity,
                        "medicines": pair_names,
                        "message": f"{pair_names[0]} + {pair_names[1]}: {advice}",
                    })

    return warnings


def expire_stale_reservations(db):
    db.execute("""
        UPDATE reservations
        SET status = 'Expired'
        WHERE status = 'Pending'
          AND (
              (expires_at IS NOT NULL AND expires_at != '' AND datetime(expires_at) <= datetime('now'))
              OR ((expires_at IS NULL OR expires_at = '') AND created_at IS NOT NULL AND datetime(created_at, '+2 hours') <= datetime('now'))
          )
    """)
    db.commit()


def compute_seconds_remaining(expires_at_val):
    raw = str(expires_at_val or "").strip()
    if not raw:
        return 0
    cleaned = raw.replace("T", " ").split(".")[0].replace("Z", "")
    try:
        exp_dt = datetime.strptime(cleaned, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        now_dt = datetime.now(timezone.utc)
        return max(0, int((exp_dt - now_dt).total_seconds()))
    except ValueError:
        return 0


def calculate_haversine(lat1, lon1, lat2, lon2):
    if None in (lat1, lon1, lat2, lon2):
        return None
    try:
        lat1, lon1, lat2, lon2 = float(lat1), float(lon1), float(lat2), float(lon2)
    except (TypeError, ValueError):
        return None
    radius_km = 6371.0
    dlat, dlon = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return round(radius_km * (2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))), 2)


def is_allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def save_file(file_obj):
    if not file_obj or not file_obj.filename:
        return None
    safe_name = secure_filename(file_obj.filename)
    if not safe_name or not is_allowed_file(safe_name):
        return None
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    stem, ext = os.path.splitext(safe_name)
    ext_lower = ext.lower().lstrip(".")
    prefix = uuid.uuid4().hex[:10]

    if ext_lower in ("png", "jpg", "jpeg", "gif"):
        try:
            from PIL import Image

            raw_bytes = file_obj.read()
            with Image.open(io.BytesIO(raw_bytes)) as img:
                webp_name = f"{prefix}_{stem}.webp"
                webp_path = os.path.join(app.config["UPLOAD_FOLDER"], webp_name)
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
                img.save(webp_path, "WEBP", quality=84, method=4)
                return webp_name
        except Exception:
            try:
                file_obj.stream.seek(0)
            except Exception:
                pass

    unique_name = f"{prefix}_{safe_name}"
    filepath = os.path.join(app.config["UPLOAD_FOLDER"], unique_name)
    file_obj.save(filepath)
    return unique_name


def verify_shop_password(stored_password, candidate_password):
    """Verify hashed or legacy plaintext passwords. Returns (matched, needs_rehash)."""
    if not stored_password or not candidate_password:
        return False, False
    looks_hashed = stored_password.startswith(("scrypt:", "pbkdf2:"))
    try:
        if check_password_hash(stored_password, candidate_password):
            return True, False
    except ValueError:
        pass
    if not looks_hashed and stored_password == candidate_password:
        return True, True
    return False, False


# --- PWA, CRAWLER & STATIC ROUTES --- #

@app.route("/favicon.ico")
def favicon_ico():
    icon_dir = os.path.join(app.root_path, "static", "icons")
    ico_path = os.path.join(icon_dir, "favicon.ico")
    if os.path.exists(ico_path):
        return send_from_directory(icon_dir, "favicon.ico", mimetype="image/x-icon")
    return send_from_directory(icon_dir, "icon-192.svg", mimetype="image/svg+xml")


@app.route("/robots.txt")
def robots_txt():
    base = get_base_url()
    lines = [
        "User-agent: Googlebot",
        "Allow: /",
        "Disallow: /logout",
        "Disallow: /admin/logout",
        "Disallow: /dashboard/export_csv",
        "",
        "User-agent: Googlebot-Image",
        "Allow: /static/images/",
        "Allow: /static/icons/",
        "",
        "User-agent: *",
        "Allow: /",
        "Disallow: /logout",
        "Disallow: /admin/logout",
        "Disallow: /dashboard/export_csv",
        "",
        f"Sitemap: {base}/sitemap.xml",
        "",
    ]
    return Response("\n".join(lines), mimetype="text/plain; charset=utf-8")


@app.route("/google<token>.html")
def google_search_console_file(token):
    configured = os.environ.get("GOOGLE_VERIFICATION_TOKEN", "").strip()
    if configured and hmac.compare_digest(token, configured):
        body = f"google-site-verification: google{configured}.html"
        return Response(body, mimetype="text/html; charset=utf-8")
    return render_not_found()


@app.route("/manifest.json")
def pwa_manifest():
    return send_from_directory(
        os.path.join(app.root_path, "static"),
        "manifest.json",
        mimetype="application/manifest+json",
    )


@app.route("/sw.js")
def pwa_service_worker():
    res = send_from_directory(
        os.path.join(app.root_path, "static"),
        "sw.js",
        mimetype="application/javascript",
    )
    res.headers["Service-Worker-Allowed"] = "/"
    res.headers["Cache-Control"] = "no-store, max-age=0"
    return res


@app.route("/uploads/<path:filename>")
def serve_upload(filename):
    safe = os.path.basename(filename)
    full = os.path.join(app.config["UPLOAD_FOLDER"], safe)
    if os.path.exists(full):
        return send_from_directory(app.config["UPLOAD_FOLDER"], safe)
    stem, ext = os.path.splitext(safe)
    alt_ext = ".webp" if ext.lower() != ".webp" else ".png"
    alt_name = stem + alt_ext
    if os.path.exists(os.path.join(app.config["UPLOAD_FOLDER"], alt_name)):
        return send_from_directory(app.config["UPLOAD_FOLDER"], alt_name)
    return render_not_found()


@app.route("/api/health")
def api_health():
    db = get_db()
    cat_row = db.execute("SELECT COUNT(*) FROM medicine_catalog").fetchone()
    catalog_count = int(cat_row[0]) if cat_row else 0
    return jsonify({
        "status": "ok",
        "db_engine": "postgresql" if get_active_postgres_url() else "sqlite",
        "catalog_count": catalog_count,
        "supabase_project_ref": os.environ.get("SUPABASE_PROJECT_REF", "mqgejhfudhnliyyzomur"),
    })


@app.route("/api/catalog")
def api_catalog():
    q = request.args.get("q", "").strip()
    generic_only = request.args.get("generic_only", "").lower() in ("1", "true", "yes")
    limit = min(50, max(1, request.args.get("limit", type=int, default=12)))

    db = get_db()
    if not q:
        where_sql = "WHERE is_generic = 1" if generic_only else ""
        rows = db.execute(f"""
            SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
            FROM medicine_catalog
            {where_sql}
            ORDER BY id ASC
            LIMIT ?
        """, (limit,)).fetchall()
    else:
        prefix_term = f"{q}%"
        any_term = f"%{q}%"
        gen_clause = "AND is_generic = 1" if generic_only else ""
        rows = db.execute(f"""
            SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
            FROM medicine_catalog
            WHERE (LOWER(med_name) LIKE LOWER(?) OR LOWER(salt_composition) LIKE LOWER(?))
            {gen_clause}
            ORDER BY
                CASE WHEN LOWER(med_name) LIKE LOWER(?) THEN 0 ELSE 1 END,
                is_generic DESC,
                mrp ASC
            LIMIT ?
        """, (any_term, any_term, prefix_term, limit)).fetchall()

    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "med_name": r["med_name"],
            "manufacturer": r["manufacturer"] or "",
            "salt_composition": r["salt_composition"] or "",
            "pack_size": r["pack_size"] or "",
            "mrp": round(float(r["mrp"] or 0.0), 2),
            "is_generic": bool(r["is_generic"]),
            "rx_required": infer_rx_required(r["med_name"], r["salt_composition"], r["rx_required"]),
            "source": r["source"] or "Indian Medicine Catalog",
        })
    return jsonify(out)


@app.route("/api/csrf-token")
def api_csrf_token():
    return jsonify({"csrf_token": get_csrf_token()})


# --- PUBLIC SSR, SITEMAP & LIVE SEARCH API --- #

HOME_FAQS = [
    {
        "question": "How does a 2-hour pharmacy stock hold work on MEDI-Finder?",
        "answer": "Select an in-stock medicine at a Drug-License verified pharmacy, enter your 10-digit mobile number, and choose a quantity. MEDI-Finder locks those units against live store stock for 120 minutes and issues a 4-digit pickup code (MF-XXXX). Show the code at the pharmacy counter and pay the store directly at pickup.",
    },
    {
        "question": "Are PMBJP Jan Aushadhi generic substitutes chemically identical to branded medicines?",
        "answer": "Yes. Generic formulations distributed under the Pradhan Mantri Bhartiya Janaushadhi Pariyojana (PMBJP) contain the exact same active pharmaceutical salt and strength tested in NABL-accredited laboratories. Across MEDI-Finder's 11,407-item catalog, PMBJP generics average Rs. 122.16 per pack compared to Rs. 427.45 for branded equivalents (71.42% lower average MRP).",
    },
    {
        "question": "Do I need a doctor's prescription to pick up Schedule H medicines?",
        "answer": "Yes. Under India's Drugs and Cosmetics Rules (CDSCO), antibiotics, antidiabetics, antihypertensives, and other Schedule H medications require a valid prescription from a registered medical practitioner. MEDI-Finder flags Schedule H medicines upfront so you bring your prescription to the licensed pharmacist at counter pickup.",
    },
    {
        "question": "How does MEDI-Finder calculate pharmacy distance and travel time?",
        "answer": "Initial search results sort nearby pharmacies using Haversine coordinates from your GPS pin or typed PIN/street, and clicking Directions draws the turn-by-turn road route and estimated drive time via Open Source Routing Machine (OSRM) on the interactive map.",
    },
    {
        "question": "Can I match an entire multi-medicine prescription to one nearby store?",
        "answer": "Yes. Open the 1-Stop Prescription Matcher, add up to 15 medicines or active salts, and MEDI-Finder ranks verified local stores by how many items they have in stock right now, total estimated Rs. bill, and distance, while checking for duplicate salts or clinically significant drug interactions.",
    },
    {
        "question": "How are local pharmacies verified before their stock appears publicly?",
        "answer": "Every pharmacy submits its state Drug License number, license document scan, and store-front photograph during registration. Stores remain in Pending status and are hidden from public search until an administrator verifies their Drug License credentials.",
    },
]

COMMON_CLINICAL_SALTS = {
    "paracetamol": {
        "display_name": "Paracetamol (Acetaminophen)",
        "therapeutic_class": "Analgesic & Antipyretic",
        "rx_required": False,
        "summary": "Used to relieve mild-to-moderate fever, headache, toothache, and musculoskeletal pain. Standard adult tablet strengths in India include 500 mg and 650 mg.",
        "safety_note": "Avoid combining multiple fever or cold combinations containing Paracetamol/PCM; adult daily intake should not exceed 4,000 mg in 24 hours without physician supervision.",
    },
    "aspirin": {
        "display_name": "Aspirin (Acetylsalicylic Acid)",
        "therapeutic_class": "Antiplatelet & Salicylate Analgesic",
        "rx_required": False,
        "summary": "Low-dose enteric-coated tablets (75 mg / 150 mg) are prescribed for cardiovascular antiplatelet protection; higher strengths relieve acute inflammation and pain.",
        "safety_note": "Combining Aspirin with NSAID painkillers (such as Ibuprofen or Diclofenac) or anticoagulants elevates gastrointestinal bleeding risk.",
    },
    "azithromycin": {
        "display_name": "Azithromycin",
        "therapeutic_class": "Macrolide Antibiotic (Schedule H)",
        "rx_required": True,
        "summary": "Broad-spectrum macrolide antibiotic (commonly 250 mg or 500 mg) indicated for bacterial respiratory, ear, throat, and skin infections.",
        "safety_note": "Schedule H prescription antibiotic. Complete the full prescribed course even if symptoms improve early; ineffective against viral colds or flu.",
    },
    "metformin": {
        "display_name": "Metformin Hydrochloride",
        "therapeutic_class": "Biguanide Antidiabetic (Schedule H)",
        "rx_required": True,
        "summary": "First-line oral blood-glucose-lowering therapy for Type 2 diabetes mellitus, available in immediate-release and sustained-release (SR) 500 mg / 1000 mg tablets.",
        "safety_note": "Schedule H prescription medicine. Typically taken with meals to minimize gastrointestinal discomfort.",
    },
    "amoxicillin": {
        "display_name": "Amoxicillin",
        "therapeutic_class": "Penicillin-Class Antibiotic (Schedule H)",
        "rx_required": True,
        "summary": "Beta-lactam antibacterial agent used alone or combined with Clavulanic Acid for bacterial ENT, dental, urinary, and lower respiratory infections.",
        "safety_note": "Contraindicated in patients with known penicillin or cephalosporin hypersensitivity. Valid doctor's prescription required at pickup.",
    },
    "pantoprazole": {
        "display_name": "Pantoprazole",
        "therapeutic_class": "Proton Pump Inhibitor (Schedule H)",
        "rx_required": True,
        "summary": "Gastric acid suppressant (40 mg enteric-coated tablet or capsule) prescribed for gastroesophageal reflux disease (GERD), peptic ulcers, and NSAID gastroprotection.",
        "safety_note": "Swallow enteric-coated tablets whole 30 minutes before breakfast unless directed otherwise by your physician.",
    },
    "atorvastatin": {
        "display_name": "Atorvastatin",
        "therapeutic_class": "HMG-CoA Reductase Inhibitor / Statin (Schedule H)",
        "rx_required": True,
        "summary": "Lipid-lowering statin (10 mg, 20 mg, 40 mg) prescribed to lower LDL cholesterol, triglycerides, and long-term cardiovascular risk.",
        "safety_note": "Report unexplained persistent muscle pain or weakness to your physician. Requires a valid prescription.",
    },
    "cetirizine": {
        "display_name": "Cetirizine Hydrochloride",
        "therapeutic_class": "Second-Generation Antihistamine",
        "rx_required": False,
        "summary": "Antihistamine (10 mg tablet or 5 mg/5 ml syrup) used for seasonal allergic rhinitis, sneezing, watery eyes, and urticaria (hives).",
        "safety_note": "May cause mild drowsiness in sensitive individuals; avoid combining with sedatives or alcohol before driving.",
    },
    "amlodipine": {
        "display_name": "Amlodipine Besylate",
        "therapeutic_class": "Calcium Channel Blocker Antihypertensive (Schedule H)",
        "rx_required": True,
        "summary": "Once-daily antihypertensive and antianginal tablet (2.5 mg, 5 mg, 10 mg) used to manage high blood pressure and chronic stable angina.",
        "safety_note": "Do not stop blood-pressure medication abruptly without consulting your prescribing physician.",
    },
    "ibuprofen": {
        "display_name": "Ibuprofen",
        "therapeutic_class": "Non-Steroidal Anti-Inflammatory Drug (NSAID)",
        "rx_required": False,
        "summary": "Anti-inflammatory analgesic (200 mg / 400 mg) used for dental pain, dysmenorrhea, fever, and joint inflammation.",
        "safety_note": "Take with food or milk to protect the stomach lining; avoid combining with other NSAIDs or low-dose Aspirin.",
    },
}


def render_not_found(message="The page, pharmacy, or active salt guide you requested does not exist or may have moved."):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": "Endpoint not found"}), 404
    return (
        render_template(
            "404.html",
            error_message=message,
            canonical_url=build_canonical_url(request.path),
        ),
        404,
    )


@app.errorhandler(404)
def handle_404_error(_err):
    return render_not_found()


def fetch_platform_ssr_stats(db):
    cat_row = db.execute("""
        SELECT
            COUNT(*) AS total_count,
            SUM(CASE WHEN is_generic = 1 THEN 1 ELSE 0 END) AS generic_count,
            SUM(CASE WHEN is_generic = 0 THEN 1 ELSE 0 END) AS branded_count,
            AVG(CASE WHEN is_generic = 0 AND mrp > 0 THEN mrp END) AS branded_avg,
            AVG(CASE WHEN is_generic = 1 AND mrp > 0 THEN mrp END) AS generic_avg
        FROM medicine_catalog
    """).fetchone()

    total_catalog = int(cat_row["total_count"] or 0) if cat_row else 0
    generic_count = int(cat_row["generic_count"] or 0) if cat_row else 0
    branded_count = int(cat_row["branded_count"] or 0) if cat_row else 0
    branded_avg = float(cat_row["branded_avg"] or 427.45) if cat_row and cat_row["branded_avg"] else 427.45
    generic_avg = float(cat_row["generic_avg"] or 122.16) if cat_row and cat_row["generic_avg"] else 122.16
    savings_pct = round(((branded_avg - generic_avg) / branded_avg) * 100.0, 2) if branded_avg > 0 else 71.42

    shop_row = db.execute("SELECT COUNT(*) FROM shops WHERE status = 'Verified'").fetchone()
    verified_shops = int(shop_row[0] or 0) if shop_row else 0

    inv_row = db.execute("""
        SELECT COUNT(*)
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        WHERE s.status = 'Verified'
    """).fetchone()
    live_skus = int(inv_row[0] or 0) if inv_row else 0

    return {
        "total_catalog": total_catalog,
        "generic_count": generic_count,
        "branded_count": branded_count,
        "branded_avg": round(branded_avg, 2),
        "generic_avg": round(generic_avg, 2),
        "savings_pct": savings_pct,
        "verified_shops": verified_shops,
        "live_skus": live_skus,
    }


def fetch_verified_shops_ssr(db, limit=24):
    rows = db.execute("""
        SELECT
            s.id,
            s.name,
            s.city,
            s.lat,
            s.lng,
            s.phone,
            s.opening_hours,
            s.license_number,
            COUNT(i.id) AS medicine_count,
            MIN(CASE WHEN i.price > 0 THEN i.price END) AS min_price
        FROM shops s
        LEFT JOIN inventory i ON i.shop_id = s.id
        WHERE s.status = 'Verified'
        GROUP BY s.id
        ORDER BY medicine_count DESC, s.id ASC
        LIMIT ?
    """, (limit,)).fetchall()
    shops = []
    for r in rows:
        d = dict(r)
        is_24x7, is_open_now = evaluate_shop_open_status(d.get("opening_hours"))
        d["is_24x7"] = is_24x7
        d["is_open_now"] = is_open_now
        d["canonical_path"] = shop_canonical_path(d["id"], d["name"])
        d["city_display"] = (d.get("city") or "Patna").strip() or "Patna"
        shops.append(d)
    return shops


def fetch_featured_salts_ssr(db, limit=10):
    results = []
    for slug, info in list(COMMON_CLINICAL_SALTS.items())[:limit]:
        like_term = f"%{slug.replace('-', ' ')}%"
        stat = db.execute("""
            SELECT
                COUNT(*) AS cnt,
                MIN(CASE WHEN is_generic = 1 AND mrp > 0 THEN mrp END) AS min_gen_mrp,
                MIN(CASE WHEN is_generic = 0 AND mrp > 0 THEN mrp END) AS min_brand_mrp,
                MAX(CASE WHEN is_generic = 0 AND mrp > 0 THEN mrp END) AS max_brand_mrp
            FROM medicine_catalog
            WHERE LOWER(salt_composition) LIKE LOWER(?)
        """, (like_term,)).fetchone()
        inv_stat = db.execute("""
            SELECT COUNT(*) AS live_cnt
            FROM inventory i
            JOIN shops s ON s.id = i.shop_id
            WHERE s.status = 'Verified'
              AND (LOWER(i.salt_composition) LIKE LOWER(?) OR LOWER(i.med_name) LIKE LOWER(?))
        """, (like_term, like_term)).fetchone()
        results.append({
            "slug": slug,
            "display_name": info["display_name"],
            "therapeutic_class": info["therapeutic_class"],
            "rx_required": info["rx_required"],
            "catalog_count": int(stat["cnt"] or 0) if stat else 0,
            "min_gen_mrp": round(float(stat["min_gen_mrp"]), 2) if stat and stat["min_gen_mrp"] else None,
            "min_brand_mrp": round(float(stat["min_brand_mrp"]), 2) if stat and stat["min_brand_mrp"] else None,
            "live_stock_count": int(inv_stat["live_cnt"] or 0) if inv_stat else 0,
        })
    return results


@app.route("/sitemap.xml")
def sitemap_xml():
    base = get_base_url()
    today_iso = datetime.now(IST_OFFSET).strftime("%Y-%m-%d")
    db = get_db()

    urls = [
        (f"{base}/", "daily", "1.0"),
        (f"{base}/pharmacies", "daily", "0.9"),
        (f"{base}/medicines", "daily", "0.9"),
        (f"{base}/about", "weekly", "0.8"),
        (f"{base}/register", "monthly", "0.7"),
        (f"{base}/login", "monthly", "0.5"),
    ]

    for shop in fetch_verified_shops_ssr(db, limit=200):
        urls.append((f"{base}{shop['canonical_path']}", "daily", "0.8"))

    seen_salts = set()
    for slug in COMMON_CLINICAL_SALTS:
        seen_salts.add(slug)
        urls.append((f"{base}/salt/{slug}", "weekly", "0.8"))

    extra_salts = db.execute("""
        SELECT salt_composition, COUNT(*) AS c
        FROM medicine_catalog
        WHERE salt_composition IS NOT NULL AND salt_composition != ''
        GROUP BY salt_composition
        ORDER BY c DESC
        LIMIT 35
    """).fetchall()
    for row in extra_salts:
        s_slug = salt_slug(row["salt_composition"])
        if s_slug and len(s_slug) >= 3 and s_slug not in seen_salts:
            seen_salts.add(s_slug)
            urls.append((f"{base}/salt/{s_slug}", "weekly", "0.7"))

    xml_items = []
    for loc, freq, prio in urls:
        xml_items.append(
            "  <url>\n"
            f"    <loc>{xml_escape(loc)}</loc>\n"
            f"    <lastmod>{today_iso}</lastmod>\n"
            f"    <changefreq>{freq}</changefreq>\n"
            f"    <priority>{prio}</priority>\n"
            "  </url>"
        )
    xml_doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(xml_items)
        + "\n</urlset>\n"
    )
    return Response(xml_doc, mimetype="application/xml; charset=utf-8")


@app.route("/")
def index():
    db = get_db()
    expire_stale_reservations(db)
    initial_q = request.args.get("q", "").strip()
    initial_city = request.args.get("city", "").strip()

    params = []
    where_clauses = ["s.status = 'Verified'", "i.stock_quantity > 0"]
    if initial_q:
        like_q = f"%{initial_q}%"
        where_clauses.append("(LOWER(i.med_name) LIKE LOWER(?) OR LOWER(i.salt_composition) LIKE LOWER(?))")
        params.extend([like_q, like_q])
    if initial_city:
        where_clauses.append("LOWER(COALESCE(s.city, '')) LIKE LOWER(?)")
        params.append(f"%{initial_city}%")

    where_sql = " AND ".join(where_clauses)
    inv_rows = db.execute(f"""
        SELECT
            i.id AS med_id,
            i.med_name,
            i.salt_composition,
            i.dosage,
            i.price,
            i.stock_quantity,
            i.rx_required,
            s.id AS shop_id,
            s.name AS shop_name,
            s.city AS shop_city,
            s.opening_hours,
            COALESCE(SUM(CASE WHEN r.status = 'Pending' THEN r.quantity ELSE 0 END), 0) AS reserved_qty
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        LEFT JOIN reservations r ON r.inventory_id = i.id AND r.status = 'Pending'
        WHERE {where_sql}
        GROUP BY i.id, s.id
        ORDER BY i.price ASC, i.id ASC
        LIMIT 8
    """, tuple(params)).fetchall()

    ssr_inventory = []
    for row in inv_rows:
        d = dict(row)
        avail = max(0, int(d["stock_quantity"] or 0) - int(d["reserved_qty"] or 0))
        d["available_quantity"] = avail
        d["rx_flag"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        d["shop_url"] = shop_canonical_path(d["shop_id"], d["shop_name"])
        d["salt_url"] = f"/salt/{salt_slug(d['salt_composition'])}" if d.get("salt_composition") else "/medicines"
        ssr_inventory.append(d)

    stats = fetch_platform_ssr_stats(db)
    verified_shops = fetch_verified_shops_ssr(db, limit=6)
    featured_salts = fetch_featured_salts_ssr(db, limit=8)

    return render_template(
        "index.html",
        initial_query=initial_q,
        initial_city=initial_city,
        ssr_inventory=ssr_inventory,
        ssr_shops=verified_shops,
        ssr_salts=featured_salts,
        ssr_stats=stats,
        ssr_faqs=HOME_FAQS,
        canonical_url=build_canonical_url("/"),
    )


@app.route("/pharmacies")
def pharmacies_directory():
    db = get_db()
    city_filter = request.args.get("city", "").strip()
    shops = fetch_verified_shops_ssr(db, limit=100)
    if city_filter:
        shops = [s for s in shops if city_filter.lower() in (s.get("city_display") or "").lower()]
    stats = fetch_platform_ssr_stats(db)
    return render_template(
        "pharmacies.html",
        shops=shops,
        city_filter=city_filter,
        ssr_stats=stats,
        canonical_url=build_canonical_url("/pharmacies"),
    )


@app.route("/pharmacy/<int:shop_id>")
@app.route("/pharmacy/<int:shop_id>-<slug>")
def pharmacy_detail(shop_id, slug=None):
    db = get_db()
    expire_stale_reservations(db)
    shop_row = db.execute(
        "SELECT id, name, city, lat, lng, phone, opening_hours, license_number, status FROM shops WHERE id = ?",
        (shop_id,),
    ).fetchone()
    if not shop_row or shop_row["status"] != "Verified":
        return render_not_found("This pharmacy could not be found or has not completed Drug-License verification.")

    expected_slug = slugify_text(shop_row["name"])
    canonical_path = f"/pharmacy/{shop_id}-{expected_slug}"
    if slug != expected_slug:
        return redirect(canonical_path, code=301)

    shop = dict(shop_row)
    is_24x7, is_open_now = evaluate_shop_open_status(shop.get("opening_hours"))
    shop["is_24x7"] = is_24x7
    shop["is_open_now"] = is_open_now
    shop["city_display"] = (shop.get("city") or "Patna").strip() or "Patna"

    inv_rows = db.execute("""
        SELECT
            i.id,
            i.med_name,
            i.salt_composition,
            i.dosage,
            i.price,
            i.stock_quantity,
            i.rx_required,
            i.expiry_date,
            COALESCE(SUM(CASE WHEN r.status = 'Active' THEN r.quantity ELSE 0 END), 0) AS reserved_qty
        FROM inventory i
        LEFT JOIN reservations r ON r.inventory_id = i.id AND r.status = 'Active'
        WHERE i.shop_id = ?
        GROUP BY i.id
        ORDER BY i.med_name ASC
    """, (shop_id,)).fetchall()

    medicines = []
    for r in inv_rows:
        d = dict(r)
        d["available_quantity"] = max(0, int(d["stock_quantity"] or 0) - int(d["reserved_qty"] or 0))
        d["rx_flag"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        d["salt_url"] = f"/salt/{salt_slug(d['salt_composition'])}" if d.get("salt_composition") else "/medicines"
        medicines.append(d)

    other_shops = [s for s in fetch_verified_shops_ssr(db, limit=6) if s["id"] != shop_id][:4]
    return render_template(
        "pharmacy_detail.html",
        shop=shop,
        medicines=medicines,
        other_shops=other_shops,
        canonical_url=build_canonical_url(canonical_path),
    )


@app.route("/medicines")
def medicines_directory():
    db = get_db()
    q = request.args.get("q", "").strip()
    generic_only = request.args.get("generic", "").lower() in ("1", "true", "yes")
    stats = fetch_platform_ssr_stats(db)
    featured_salts = fetch_featured_salts_ssr(db, limit=10)

    params = []
    clauses = []
    if q:
        like_q = f"%{q}%"
        clauses.append("(LOWER(med_name) LIKE LOWER(?) OR LOWER(salt_composition) LIKE LOWER(?))")
        params.extend([like_q, like_q])
    if generic_only:
        clauses.append("is_generic = 1")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    cat_rows = db.execute(f"""
        SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
        FROM medicine_catalog
        {where_sql}
        ORDER BY is_generic DESC, mrp ASC, id ASC
        LIMIT 36
    """, tuple(params)).fetchall()

    catalog_items = []
    for r in cat_rows:
        d = dict(r)
        d["rx_flag"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        d["salt_url"] = f"/salt/{salt_slug(d['salt_composition'])}" if d.get("salt_composition") else "/medicines"
        catalog_items.append(d)

    return render_template(
        "medicines.html",
        q=q,
        generic_only=generic_only,
        ssr_stats=stats,
        featured_salts=featured_salts,
        catalog_items=catalog_items,
        canonical_url=build_canonical_url("/medicines"),
    )


@app.route("/salt/<slug>")
def salt_detail(slug):
    clean_slug = slugify_text(slug)
    if clean_slug != slug:
        return redirect(f"/salt/{clean_slug}", code=301)

    db = get_db()
    expire_stale_reservations(db)
    search_phrase = clean_slug.replace("-", " ")
    like_term = f"%{search_phrase}%"

    curated = COMMON_CLINICAL_SALTS.get(clean_slug)

    cat_rows = db.execute("""
        SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
        FROM medicine_catalog
        WHERE LOWER(salt_composition) LIKE LOWER(?) OR LOWER(med_name) LIKE LOWER(?)
        ORDER BY is_generic DESC, mrp ASC
        LIMIT 40
    """, (like_term, like_term)).fetchall()

    inv_rows = db.execute("""
        SELECT
            i.id,
            i.med_name,
            i.salt_composition,
            i.dosage,
            i.price,
            i.stock_quantity,
            i.rx_required,
            s.id AS shop_id,
            s.name AS shop_name,
            s.city AS shop_city,
            COALESCE(SUM(CASE WHEN r.status = 'Pending' THEN r.quantity ELSE 0 END), 0) AS reserved_qty
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        LEFT JOIN reservations r ON r.inventory_id = i.id AND r.status = 'Pending'
        WHERE s.status = 'Verified'
          AND (LOWER(i.salt_composition) LIKE LOWER(?) OR LOWER(i.med_name) LIKE LOWER(?))
        GROUP BY i.id, s.id
        ORDER BY i.price ASC
        LIMIT 20
    """, (like_term, like_term)).fetchall()

    if not curated and not cat_rows and not inv_rows:
        return render_not_found(f"No verified formulations or active salt records matched '{search_phrase}'.")

    display_name = (
        curated["display_name"]
        if curated
        else (cat_rows[0]["salt_composition"] if cat_rows and cat_rows[0]["salt_composition"] else search_phrase.title())
    )
    rx_req = curated["rx_required"] if curated else infer_rx_required("", display_name, 0)
    therapeutic_class = curated["therapeutic_class"] if curated else ("Schedule H Prescription Salt" if rx_req else "Active Pharmaceutical Ingredient")
    summary_text = (
        curated["summary"]
        if curated
        else f"Standardized pharmaceutical formulations containing {display_name} listed across Indian branded manufacturers and PMBJP Jan Aushadhi generic stores."
    )
    safety_note = (
        curated["safety_note"]
        if curated
        else "Verify tablet strength and dosage schedule with a registered physician or licensed pharmacist before substituting brands."
    )

    catalog_list = []
    gen_prices = []
    brand_prices = []
    for r in cat_rows:
        d = dict(r)
        mrp_val = float(d.get("mrp") or 0.0)
        if mrp_val > 0:
            if d.get("is_generic"):
                gen_prices.append(mrp_val)
            else:
                brand_prices.append(mrp_val)
        d["rx_flag"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        catalog_list.append(d)

    local_stock = []
    for r in inv_rows:
        d = dict(r)
        d["available_quantity"] = max(0, int(d["stock_quantity"] or 0) - int(d["reserved_qty"] or 0))
        d["shop_url"] = shop_canonical_path(d["shop_id"], d["shop_name"])
        local_stock.append(d)

    min_gen = round(min(gen_prices), 2) if gen_prices else None
    max_brand = round(max(brand_prices), 2) if brand_prices else None
    savings_pct = (
        round(((max_brand - min_gen) / max_brand) * 100.0, 1)
        if (min_gen and max_brand and max_brand > min_gen)
        else None
    )

    salt_faqs = [
        {
            "question": f"Can I substitute a branded {display_name} medicine with a Jan Aushadhi generic?",
            "answer": f"Formulations sharing the exact active salt ({display_name}), strength, and dosage form deliver the same active pharmaceutical ingredient. Confirm strength equivalence and release profile (immediate vs sustained release) with your pharmacist before switching.",
        },
        {
            "question": f"Is a doctor's prescription required to buy {display_name} in India?",
            "answer": (
                f"Yes. {display_name} falls under CDSCO Schedule H regulations and requires a valid prescription presented at pharmacy pickup."
                if rx_req
                else f"Standard over-the-counter strengths of {display_name} are dispensed by licensed pharmacies, though combination or higher-dose packs may require a prescription."
            ),
        },
    ]

    related_salts = [s for s in fetch_featured_salts_ssr(db, limit=7) if s["slug"] != clean_slug][:6]

    return render_template(
        "salt_detail.html",
        slug=clean_slug,
        search_phrase=search_phrase,
        display_name=display_name,
        therapeutic_class=therapeutic_class,
        rx_required=rx_req,
        summary_text=summary_text,
        safety_note=safety_note,
        min_gen=min_gen,
        max_brand=max_brand,
        savings_pct=savings_pct,
        catalog_list=catalog_list,
        local_stock=local_stock,
        salt_faqs=salt_faqs,
        related_salts=related_salts,
        canonical_url=build_canonical_url(f"/salt/{clean_slug}"),
    )


@app.route("/about")
def about_page():
    db = get_db()
    stats = fetch_platform_ssr_stats(db)
    verified_shops = fetch_verified_shops_ssr(db, limit=6)
    featured_salts = fetch_featured_salts_ssr(db, limit=6)
    return render_template(
        "about.html",
        ssr_stats=stats,
        ssr_shops=verified_shops,
        ssr_salts=featured_salts,
        canonical_url=build_canonical_url("/about"),
    )


@app.route("/api/pickup-qr.svg")
def api_pickup_qr_svg():
    raw_code = (request.args.get("code") or "MF-0000").strip().upper()
    clean_code = re.sub(r"[^A-Z0-9-]", "", raw_code)[:20] or "MF-0000"
    verify_url = build_canonical_url(f"/verify-hold/{clean_code}")
    try:
        import segno

        qr = segno.make(verify_url, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=5, border=2, dark="#0f766e", light="#ffffff")
        svg_bytes = buf.getvalue()
    except Exception:
        fallback_svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="164" height="164" viewBox="0 0 164 164">'
            f'<rect width="164" height="164" rx="12" fill="#f0fdfa" stroke="#0f766e" stroke-width="3"/>'
            f'<text x="82" y="76" text-anchor="middle" font-family="sans-serif" font-size="13" fill="#0f766e">COUNTER HOLD</text>'
            f'<text x="82" y="102" text-anchor="middle" font-family="monospace" font-weight="bold" font-size="20" fill="#134e4a">{xml_escape(clean_code)}</text>'
            f"</svg>"
        )
        svg_bytes = fallback_svg.encode("utf-8")

    res = Response(svg_bytes, mimetype="image/svg+xml; charset=utf-8")
    res.headers["Cache-Control"] = "public, max-age=3600"
    return res


@app.route("/verify-hold/<pickup_code>")
def verify_hold_pass(pickup_code):
    clean_code = re.sub(r"[^A-Z0-9-]", "", (pickup_code or "").strip().upper())[:20]
    if not clean_code:
        return render_not_found("Invalid counter pickup code.")

    db = get_db()
    expire_stale_reservations(db)
    row = db.execute("""
        SELECT
            r.id AS reservation_id,
            r.customer_phone,
            r.customer_name,
            COALESCE(r.quantity, 1) AS quantity,
            COALESCE(r.status, 'Pending') AS status,
            r.pickup_code,
            r.created_at,
            r.expires_at,
            i.med_name,
            i.salt_composition,
            i.dosage,
            i.price,
            i.rx_required,
            s.id AS shop_id,
            s.name AS shop_name,
            s.city
        FROM reservations r
        JOIN inventory i ON i.id = r.inventory_id
        JOIN shops s ON s.id = i.shop_id
        WHERE UPPER(r.pickup_code) = ?
        ORDER BY r.id DESC
        LIMIT 1
    """, (clean_code,)).fetchone()
    if not row:
        return render_not_found(f"No counter reservation matched pickup code '{clean_code}'.")

    d = dict(row)
    digits = normalize_phone_digits(d.get("customer_phone") or "")
    d["masked_phone"] = f"******{digits[-4:]}" if len(digits) >= 4 else "Verified Customer"
    qty = int(d.get("quantity") or 1)
    unit_price = float(d.get("price") or 0.0)
    d["total_price"] = round(qty * unit_price, 2)
    d["rx_required"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
    d["shop_url"] = shop_canonical_path(d["shop_id"], d["shop_name"])
    return render_template(
        "verify_hold.html",
        hold=d,
        canonical_url=build_canonical_url(f"/verify-hold/{clean_code}"),
    )


@app.route("/api/shops")
def api_shops():
    db = get_db()
    rows = db.execute("""
        SELECT
            s.id,
            s.name,
            s.city,
            s.lat,
            s.lng,
            s.phone,
            s.opening_hours,
            COUNT(i.id) AS medicine_count
        FROM shops s
        LEFT JOIN inventory i ON i.shop_id = s.id
        WHERE s.status = 'Verified' AND s.lat IS NOT NULL AND s.lng IS NOT NULL
        GROUP BY s.id
        ORDER BY s.id DESC
    """).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        is_24x7, is_open_now = evaluate_shop_open_status(d.get("opening_hours"))
        d["is_24x7"] = is_24x7
        d["is_open_now"] = is_open_now
        out.append(d)
    return jsonify(out)


@app.route("/api/autocomplete")
def api_autocomplete():
    q = request.args.get("q", "").strip()
    if len(q) < 1:
        return jsonify([])

    db = get_db()
    expire_stale_reservations(db)
    like_any = f"%{q}%"
    rows = db.execute("""
        SELECT
            i.med_name,
            i.salt_composition,
            i.price,
            i.stock_quantity,
            i.rx_required,
            i.expiry_date,
            s.id AS shop_id,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        WHERE s.status = 'Verified'
          AND (LOWER(i.med_name) LIKE LOWER(?) OR LOWER(i.salt_composition) LIKE LOWER(?))
    """, (like_any, like_any)).fetchall()

    grouped = {}
    q_lower = q.lower()
    for r in rows:
        if is_batch_expired(r["expiry_date"]):
            continue
        med_name = (r["med_name"] or "").strip()
        if not med_name:
            continue
        avail = max(0, int(r["stock_quantity"] or 0) - int(r["active_holds"] or 0))
        key = med_name.lower()
        salt = (r["salt_composition"] or "").strip()
        price = float(r["price"] or 0.0)
        rx = infer_rx_required(med_name, salt, r["rx_required"])

        entry = grouped.get(key)
        if not entry:
            entry = {
                "med_name": med_name,
                "salt_composition": salt,
                "min_price": price if price > 0 else None,
                "store_ids": set(),
                "in_stock_stores": set(),
                "rx_required": rx,
                "starts_with": med_name.lower().startswith(q_lower) or salt.lower().startswith(q_lower),
            }
            grouped[key] = entry
        else:
            if not entry["salt_composition"] and salt:
                entry["salt_composition"] = salt
            if price > 0 and (entry["min_price"] is None or price < entry["min_price"]):
                entry["min_price"] = price
            entry["rx_required"] = entry["rx_required"] or rx

        entry["store_ids"].add(r["shop_id"])
        if avail > 0:
            entry["in_stock_stores"].add(r["shop_id"])

    suggestions = []
    for entry in grouped.values():
        suggestions.append({
            "med_name": entry["med_name"],
            "salt_composition": entry["salt_composition"],
            "min_price": round(entry["min_price"], 2) if entry["min_price"] is not None else 0.0,
            "store_count": len(entry["store_ids"]),
            "in_stock_stores": len(entry["in_stock_stores"]),
            "rx_required": entry["rx_required"],
            "manufacturer": "",
            "pack_size": "",
            "is_catalog_only": False,
            "_rank": (0 if entry["starts_with"] else 1, -len(entry["in_stock_stores"]), entry["med_name"].lower()),
        })

    # Augment with real Indian Branded + Jan Aushadhi Catalog matches not yet in local store inventory
    if len(suggestions) < 10 and len(q) >= 2:
        cat_rows = db.execute("""
            SELECT med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
            FROM medicine_catalog
            WHERE LOWER(med_name) LIKE LOWER(?) OR LOWER(salt_composition) LIKE LOWER(?)
            ORDER BY
                CASE WHEN LOWER(med_name) LIKE LOWER(?) THEN 0 ELSE 1 END,
                is_generic DESC,
                mrp ASC
            LIMIT 12
        """, (like_any, like_any, f"{q}%")).fetchall()
        for c in cat_rows:
            cname = (c["med_name"] or "").strip()
            if not cname or cname.lower() in grouped:
                continue
            grouped[cname.lower()] = True
            csalt = (c["salt_composition"] or "").strip()
            suggestions.append({
                "med_name": cname,
                "salt_composition": csalt,
                "min_price": round(float(c["mrp"] or 0.0), 2),
                "store_count": 0,
                "in_stock_stores": 0,
                "rx_required": infer_rx_required(cname, csalt, c["rx_required"]),
                "manufacturer": c["manufacturer"] or ("PMBJP Jan Aushadhi" if c["is_generic"] else ""),
                "pack_size": c["pack_size"] or "",
                "is_catalog_only": True,
                "_rank": (2 if (cname.lower().startswith(q_lower) or csalt.lower().startswith(q_lower)) else 3, 0, cname.lower()),
            })

    suggestions.sort(key=lambda item: item["_rank"])
    for item in suggestions:
        item.pop("_rank", None)

    return jsonify(suggestions[:10])


@app.route("/api/search")
def api_search():
    query = request.args.get("query", "").strip()
    city = request.args.get("city", "").strip()
    user_lat = request.args.get("lat", type=float)
    user_lng = request.args.get("lng", type=float)
    in_stock_only = request.args.get("in_stock", "").strip().lower() in ("1", "true", "yes")
    open_now_only = request.args.get("open_now", "").strip().lower() in ("1", "true", "yes")
    only_24x7 = request.args.get("only_24x7", "").strip().lower() in ("1", "true", "yes")
    sort_by = request.args.get("sort", "").strip().lower()

    if not query:
        return jsonify([])

    db = get_db()
    expire_stale_reservations(db)

    base_select = """
    SELECT
        s.id AS shop_id,
        s.name AS shop_name,
        s.city,
        s.lat,
        s.lng,
        s.phone AS shop_phone,
        s.opening_hours,
        s.address,
        i.id AS med_id,
        i.id AS id,
        i.med_name,
        i.salt_composition,
        i.price,
        i.stock_quantity,
        i.dosage,
        i.rx_required,
        i.expiry_date,
        COALESCE((
            SELECT SUM(COALESCE(r.quantity, 1))
            FROM reservations r
            WHERE r.inventory_id = i.id AND r.status = 'Pending'
        ), 0) AS active_holds
    FROM inventory i
    JOIN shops s ON s.id = i.shop_id
    WHERE (LOWER(i.med_name) LIKE LOWER(?) OR LOWER(i.salt_composition) LIKE LOWER(?))
      AND s.status = 'Verified'
    """
    search_term = f"%{query}%"
    params = [search_term, search_term]
    sql = base_select

    if city:
        city_parts = [p.strip() for p in city.split(",") if p.strip()]
        if city_parts:
            clauses = " OR ".join(
                ["LOWER(COALESCE(s.city, '')) LIKE LOWER(?) OR LOWER(COALESCE(s.address, '')) LIKE LOWER(?)" for _ in city_parts]
            )
            sql += f" AND ({clauses})"
            for part in city_parts:
                like_val = f"%{part}%"
                params.extend([like_val, like_val])

    rows = db.execute(sql, params).fetchall()

    # If user GPS coordinates are present and Nominatim filled a suburb/locality name
    # (e.g. "Danapur" or "Sri Krishna Puri") while nearby verified shops store "Patna",
    # fall back to verified shops within 25 km of the user's actual coordinates.
    if not rows and city and user_lat is not None and user_lng is not None:
        fallback_rows = db.execute(base_select, [search_term, search_term]).fetchall()
        rows = [
            r for r in fallback_rows
            if (d := calculate_haversine(user_lat, user_lng, r["lat"], r["lng"])) is not None and d <= 25.0
        ]

    results = []
    for r in rows:
        item = dict(r)
        if is_batch_expired(item.get("expiry_date")):
            continue

        stock_qty = int(item.get("stock_quantity") or 0)
        held_qty = int(item.get("active_holds") or 0)
        available_qty = max(0, stock_qty - held_qty)
        item["available_quantity"] = available_qty
        item["distance_km"] = calculate_haversine(user_lat, user_lng, r["lat"], r["lng"])
        item["rx_required"] = infer_rx_required(
            item.get("med_name"),
            item.get("salt_composition"),
            item.get("rx_required"),
        )
        is_24x7, is_open_now = evaluate_shop_open_status(item.get("opening_hours"))
        item["is_24x7"] = is_24x7
        item["is_open_now"] = is_open_now

        if in_stock_only and available_qty <= 0:
            continue
        if only_24x7 and not is_24x7:
            continue
        if open_now_only and not is_open_now:
            continue

        results.append(item)

    if sort_by == "price_asc":
        results.sort(key=lambda x: (float(x.get("price") or 0.0), x["distance_km"] if x["distance_km"] is not None else float("inf")))
    elif sort_by == "stock_desc":
        results.sort(key=lambda x: (-int(x.get("available_quantity") or 0), x["distance_km"] if x["distance_km"] is not None else float("inf")))
    elif user_lat is not None and user_lng is not None:
        results.sort(key=lambda x: x["distance_km"] if x["distance_km"] is not None else float("inf"))

    return jsonify(results)


@app.route("/api/substitutes")
def api_substitutes():
    query = request.args.get("query", "").strip()
    salt = request.args.get("salt", "").strip()
    exclude_name = request.args.get("exclude_med_name", "").strip() or query
    ref_price = request.args.get("ref_price", type=float)
    user_lat = request.args.get("lat", type=float)
    user_lng = request.args.get("lng", type=float)

    db = get_db()
    expire_stale_reservations(db)

    if not salt and query:
        seed = db.execute("""
            SELECT salt_composition, price, med_name
            FROM inventory i
            JOIN shops s ON s.id = i.shop_id
            WHERE s.status = 'Verified'
              AND LOWER(i.med_name) LIKE LOWER(?)
              AND TRIM(COALESCE(i.salt_composition, '')) != ''
            ORDER BY i.price DESC
            LIMIT 1
        """, (f"%{query}%",)).fetchone()
        if seed:
            salt = (seed["salt_composition"] or "").strip()
            if ref_price is None:
                ref_price = float(seed["price"] or 0.0)
            if not exclude_name:
                exclude_name = seed["med_name"] or ""
        else:
            cat_seed = db.execute("""
                SELECT salt_composition, mrp, med_name
                FROM medicine_catalog
                WHERE LOWER(med_name) LIKE LOWER(?)
                  AND TRIM(COALESCE(salt_composition, '')) != ''
                ORDER BY mrp DESC
                LIMIT 1
            """, (f"%{query}%",)).fetchone()
            if cat_seed:
                salt = (cat_seed["salt_composition"] or "").strip()
                if ref_price is None:
                    ref_price = float(cat_seed["mrp"] or 0.0)
                if not exclude_name:
                    exclude_name = cat_seed["med_name"] or ""

    salts = extract_normalized_salts(query, salt)
    if not salts:
        return jsonify({"salt": salt, "substitutes": []})

    primary_salt = salts[0]
    rows = db.execute("""
        SELECT
            s.id AS shop_id,
            s.name AS shop_name,
            s.city,
            s.lat,
            s.lng,
            s.phone AS shop_phone,
            s.opening_hours,
            i.id AS med_id,
            i.med_name,
            i.salt_composition,
            i.price,
            i.stock_quantity,
            i.dosage,
            i.rx_required,
            i.expiry_date,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        WHERE s.status = 'Verified'
          AND LOWER(COALESCE(i.salt_composition, '')) LIKE LOWER(?)
    """, (f"%{primary_salt}%",)).fetchall()

    substitutes = []
    excl_lower = exclude_name.lower().strip()
    for r in rows:
        if is_batch_expired(r["expiry_date"]):
            continue
        med_name = (r["med_name"] or "").strip()
        if excl_lower and med_name.lower() == excl_lower:
            continue
        avail = max(0, int(r["stock_quantity"] or 0) - int(r["active_holds"] or 0))
        if avail <= 0:
            continue
        price = float(r["price"] or 0.0)
        savings_amt = 0.0
        savings_pct = 0
        if ref_price and ref_price > 0 and price < ref_price:
            savings_amt = round(ref_price - price, 2)
            savings_pct = int(round((savings_amt / ref_price) * 100))

        is_24x7, is_open_now = evaluate_shop_open_status(r["opening_hours"])
        substitutes.append({
            "med_id": r["med_id"],
            "id": r["med_id"],
            "med_name": med_name,
            "salt_composition": r["salt_composition"],
            "price": price,
            "available_quantity": avail,
            "dosage": r["dosage"] or "",
            "shop_id": r["shop_id"],
            "shop_name": r["shop_name"],
            "city": r["city"],
            "lat": r["lat"],
            "lng": r["lng"],
            "shop_phone": r["shop_phone"] or "",
            "opening_hours": r["opening_hours"] or "",
            "is_24x7": is_24x7,
            "is_open_now": is_open_now,
            "rx_required": infer_rx_required(med_name, r["salt_composition"], r["rx_required"]),
            "distance_km": calculate_haversine(user_lat, user_lng, r["lat"], r["lng"]),
            "savings_amount": savings_amt,
            "savings_pct": savings_pct,
        })

    substitutes.sort(
        key=lambda x: (
            float(x["price"]),
            x["distance_km"] if x["distance_km"] is not None else float("inf"),
        )
    )

    # Append real PMBJP Jan Aushadhi / Generic catalog references sharing the same active salt
    seen_sub_names = {s["med_name"].lower() for s in substitutes}
    if excl_lower:
        seen_sub_names.add(excl_lower)
    if len(substitutes) < 6:
        cat_subs = db.execute("""
            SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
            FROM medicine_catalog
            WHERE LOWER(COALESCE(salt_composition, '')) LIKE LOWER(?)
              AND mrp > 0
            ORDER BY is_generic DESC, mrp ASC
            LIMIT 8
        """, (f"%{primary_salt}%",)).fetchall()
        for cs in cat_subs:
            cname = (cs["med_name"] or "").strip()
            if not cname or cname.lower() in seen_sub_names:
                continue
            price = float(cs["mrp"] or 0.0)
            if ref_price and ref_price > 0 and price >= ref_price and not cs["is_generic"]:
                continue
            seen_sub_names.add(cname.lower())
            savings_amt = round(ref_price - price, 2) if (ref_price and ref_price > 0 and price < ref_price) else 0.0
            savings_pct = int(round((savings_amt / ref_price) * 100)) if (ref_price and ref_price > 0 and savings_amt > 0) else 0
            substitutes.append({
                "med_id": None,
                "id": None,
                "med_name": cname,
                "salt_composition": cs["salt_composition"] or "",
                "price": round(price, 2),
                "available_quantity": 0,
                "dosage": cs["pack_size"] or "",
                "shop_id": None,
                "shop_name": cs["manufacturer"] or cs["source"] or "PMBJP Jan Aushadhi Catalog",
                "city": "Official MRP Reference",
                "lat": None,
                "lng": None,
                "shop_phone": "",
                "opening_hours": "",
                "is_24x7": False,
                "is_open_now": False,
                "rx_required": infer_rx_required(cname, cs["salt_composition"], cs["rx_required"]),
                "distance_km": None,
                "savings_amount": savings_amt,
                "savings_pct": savings_pct,
                "is_catalog_reference": True,
                "is_generic": bool(cs["is_generic"]),
            })
            if len(substitutes) >= 6:
                break

    return jsonify({
        "salt": salt or primary_salt.title(),
        "reference_price": ref_price,
        "substitutes": substitutes[:6],
    })


@app.route("/api/safety-check", methods=["POST"])
def api_safety_check():
    data = request.get_json(silent=True) or {}
    raw_items = data.get("items") or []
    db = get_db()

    enriched = []
    for item in raw_items[:20]:
        if isinstance(item, str):
            term = item.strip()
            if not term:
                continue
            row = db.execute(
                "SELECT med_name, salt_composition FROM inventory WHERE LOWER(med_name) LIKE LOWER(?) LIMIT 1",
                (f"%{term}%",),
            ).fetchone()
            if row:
                enriched.append({"med_name": row["med_name"], "salt_composition": row["salt_composition"]})
            else:
                enriched.append({"med_name": term, "salt_composition": ""})
        elif isinstance(item, dict):
            med_name = str(item.get("med_name") or item.get("name") or "").strip()
            salt = str(item.get("salt_composition") or item.get("salt") or "").strip()
            if med_name and not salt:
                row = db.execute(
                    "SELECT salt_composition FROM inventory WHERE LOWER(med_name) LIKE LOWER(?) LIMIT 1",
                    (f"%{med_name}%",),
                ).fetchone()
                if row:
                    salt = row["salt_composition"] or ""
            enriched.append({"med_name": med_name, "salt_composition": salt})

    warnings = analyze_medication_safety(enriched)
    return jsonify({
        "safe": len(warnings) == 0,
        "warnings": warnings,
        "checked_count": len(enriched),
    })


@app.route("/api/prescription-match", methods=["POST"])
def api_prescription_match():
    data = request.get_json(silent=True) or {}
    raw_items = data.get("items") or []
    user_lat = data.get("lat")
    user_lng = data.get("lng")
    try:
        user_lat = float(user_lat) if user_lat is not None else None
        user_lng = float(user_lng) if user_lng is not None else None
    except (TypeError, ValueError):
        user_lat, user_lng = None, None

    requested = []
    seen = set()
    for raw in raw_items[:15]:
        term = (raw.get("name") if isinstance(raw, dict) else str(raw or "")).strip()
        if term and term.lower() not in seen:
            seen.add(term.lower())
            requested.append(term)

    if not requested:
        return jsonify({"success": False, "error": "Add at least one medicine to match."}), 400

    db = get_db()
    expire_stale_reservations(db)

    shops = db.execute("""
        SELECT id, name, city, lat, lng, phone, opening_hours, address
        FROM shops
        WHERE status = 'Verified'
    """).fetchall()

    inv_rows = db.execute("""
        SELECT
            i.id,
            i.shop_id,
            i.med_name,
            i.salt_composition,
            i.price,
            i.stock_quantity,
            i.dosage,
            i.rx_required,
            i.expiry_date,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        WHERE s.status = 'Verified'
    """).fetchall()

    by_shop = {}
    for row in inv_rows:
        if is_batch_expired(row["expiry_date"]):
            continue
        avail = max(0, int(row["stock_quantity"] or 0) - int(row["active_holds"] or 0))
        if avail <= 0:
            continue
        by_shop.setdefault(row["shop_id"], []).append(dict(row, available_quantity=avail))

    # Build clinical safety profile across the requested prescription list
    safety_inputs = []
    for term in requested:
        matched_salt = ""
        matched_label = term
        t_low = term.lower()
        for row in inv_rows:
            if t_low in (row["med_name"] or "").lower() or t_low in (row["salt_composition"] or "").lower():
                matched_label = row["med_name"] or term
                matched_salt = row["salt_composition"] or ""
                break
        safety_inputs.append({"med_name": matched_label, "salt_composition": matched_salt})
    safety_warnings = analyze_medication_safety(safety_inputs)

    ranked_shops = []
    for shop in shops:
        stock_list = by_shop.get(shop["id"], [])
        if not stock_list:
            continue

        matched_items = []
        missing_items = []
        total_price = 0.0

        for term in requested:
            t_low = term.lower()
            candidates = [
                inv for inv in stock_list
                if t_low in (inv["med_name"] or "").lower() or t_low in (inv["salt_composition"] or "").lower()
            ]
            if candidates:
                # Pick lowest-priced matching pack in that pharmacy
                candidates.sort(key=lambda c: float(c.get("price") or 0.0))
                best = candidates[0]
                price_val = float(best.get("price") or 0.0)
                total_price += price_val
                matched_items.append({
                    "requested": term,
                    "med_id": best["id"],
                    "med_name": best["med_name"],
                    "salt_composition": best["salt_composition"] or "",
                    "price": round(price_val, 2),
                    "available_quantity": best["available_quantity"],
                    "rx_required": infer_rx_required(best["med_name"], best["salt_composition"], best["rx_required"]),
                })
            else:
                missing_items.append(term)

        if not matched_items:
            continue

        dist = calculate_haversine(user_lat, user_lng, shop["lat"], shop["lng"])
        is_24x7, is_open_now = evaluate_shop_open_status(shop["opening_hours"])
        ranked_shops.append({
            "shop_id": shop["id"],
            "shop_name": shop["name"],
            "city": shop["city"] or "",
            "lat": shop["lat"],
            "lng": shop["lng"],
            "shop_phone": shop["phone"] or "",
            "opening_hours": shop["opening_hours"] or "",
            "is_24x7": is_24x7,
            "is_open_now": is_open_now,
            "distance_km": dist,
            "matched_count": len(matched_items),
            "requested_count": len(requested),
            "complete_match": len(matched_items) == len(requested),
            "total_price": round(total_price, 2),
            "matched_items": matched_items,
            "missing_items": missing_items,
        })

    ranked_shops.sort(
        key=lambda s: (
            -s["matched_count"],
            s["distance_km"] if s["distance_km"] is not None else float("inf"),
            s["total_price"],
        )
    )

    return jsonify({
        "success": True,
        "requested_items": requested,
        "safety_warnings": safety_warnings,
        "pharmacies": ranked_shops[:10],
    })


@app.route("/api/reserve", methods=["POST"])
def reserve_medicine():
    data = request.get_json(silent=True) or {}
    med_id = data.get("med_id") if data.get("med_id") is not None else data.get("id")
    phone = str(data.get("phone") or "").strip()
    customer_name = str(data.get("customer_name") or "").strip()[:80]
    raw_qty = data.get("quantity", 1)

    try:
        med_id = int(med_id)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Valid medicine selection is required"}), 400

    if not phone:
        return jsonify({"success": False, "error": "Phone number is required"}), 400

    digits_only = "".join(ch for ch in phone if ch.isdigit())
    if len(digits_only) < 7 or len(digits_only) > 15:
        return jsonify({"success": False, "error": "Please enter a valid phone number (7-15 digits)"}), 400

    norm_phone = normalize_phone_digits(phone)

    try:
        quantity = int(raw_qty)
    except (TypeError, ValueError):
        quantity = 1
    if quantity < 1:
        return jsonify({"success": False, "error": "Hold quantity must be at least 1"}), 400
    if quantity > 20:
        return jsonify({"success": False, "error": "Maximum 20 units per online hold"}), 400

    db = get_db()
    expire_stale_reservations(db)

    # Anti-spam active hold cap per normalized phone number
    max_holds = int(app.config.get("MAX_ACTIVE_HOLDS_PER_PHONE", 5))
    pending_for_phone = db.execute("""
        SELECT r.id, r.customer_phone, i.med_name, i.salt_composition
        FROM reservations r
        JOIN inventory i ON i.id = r.inventory_id
        WHERE r.status = 'Pending'
    """).fetchall()
    matching_pending = [
        r for r in pending_for_phone
        if normalize_phone_digits(r["customer_phone"]) == norm_phone
    ]
    if len(matching_pending) >= max_holds:
        return jsonify({
            "success": False,
            "error": f"Active hold limit reached ({max_holds} simultaneous holds per phone number). Cancel or complete an existing hold first.",
        }), 429

    inv_row = db.execute("""
        SELECT
            i.id,
            i.med_name,
            i.salt_composition,
            i.stock_quantity,
            i.rx_required,
            i.expiry_date,
            s.name AS shop_name,
            s.status AS shop_status,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        WHERE i.id = ?
    """, (med_id,)).fetchone()

    if not inv_row or inv_row["shop_status"] != "Verified" or is_batch_expired(inv_row["expiry_date"]):
        return jsonify({"success": False, "error": "Medicine listing is unavailable"}), 404

    available_qty = max(0, int(inv_row["stock_quantity"] or 0) - int(inv_row["active_holds"] or 0))
    if available_qty <= 0:
        return jsonify({"success": False, "error": "Sorry, all units are currently out of stock or on hold"}), 400
    if quantity > available_qty:
        return jsonify({
            "success": False,
            "error": f"Only {available_qty} unit(s) currently available for hold",
        }), 400

    pickup_code = generate_pickup_code(db)
    cur = db.cursor()
    cur.execute("""
        INSERT INTO reservations (
            inventory_id, customer_phone, customer_name, quantity, status, pickup_code, created_at, expires_at
        )
        VALUES (?, ?, ?, ?, 'Pending', ?, datetime('now'), datetime('now', '+2 hours'))
    """, (med_id, phone, customer_name, quantity, pickup_code))
    res_id = cur.lastrowid
    res_row = db.execute("SELECT expires_at FROM reservations WHERE id = ?", (res_id,)).fetchone()
    db.commit()

    # Run clinical safety check across customer's active holds + this newly reserved medicine
    combined_meds = [
        {"med_name": r["med_name"], "salt_composition": r["salt_composition"]}
        for r in matching_pending
    ] + [{"med_name": inv_row["med_name"], "salt_composition": inv_row["salt_composition"]}]
    safety_warnings = analyze_medication_safety(combined_meds)
    rx_req = infer_rx_required(inv_row["med_name"], inv_row["salt_composition"], inv_row["rx_required"])

    remaining_available = max(0, available_qty - quantity)
    return jsonify({
        "success": True,
        "status": "success",
        "message": f"Stock ({quantity} unit{'s' if quantity > 1 else ''}) placed on 2-hour hold at {inv_row['shop_name']}! Pickup Code: {pickup_code}",
        "reservation_id": res_id,
        "pickup_code": pickup_code,
        "quantity": quantity,
        "available_quantity": remaining_available,
        "expires_at": res_row["expires_at"] if res_row else None,
        "rx_required": rx_req,
        "safety_warnings": safety_warnings,
    })


@app.route("/api/my-holds")
def api_my_holds():
    phone = request.args.get("phone", "").strip()
    norm_phone = normalize_phone_digits(phone)
    if len(norm_phone) < 7:
        return jsonify({"success": False, "error": "Enter a valid 7-15 digit phone number.", "holds": []}), 400

    db = get_db()
    expire_stale_reservations(db)

    rows = db.execute("""
        SELECT
            r.id AS reservation_id,
            r.customer_phone,
            r.customer_name,
            COALESCE(r.quantity, 1) AS quantity,
            COALESCE(r.status, 'Pending') AS status,
            r.pickup_code,
            r.created_at,
            r.expires_at,
            i.id AS med_id,
            i.med_name,
            i.salt_composition,
            i.price,
            i.rx_required,
            s.id AS shop_id,
            s.name AS shop_name,
            s.city,
            s.lat,
            s.lng,
            s.phone AS shop_phone,
            s.opening_hours
        FROM reservations r
        JOIN inventory i ON i.id = r.inventory_id
        JOIN shops s ON s.id = i.shop_id
        ORDER BY
            CASE WHEN COALESCE(r.status, 'Pending') = 'Pending' THEN 0 ELSE 1 END,
            r.id DESC
    """).fetchall()

    holds = []
    pending_meds = []
    for r in rows:
        if normalize_phone_digits(r["customer_phone"]) != norm_phone:
            continue
        status = r["status"] or "Pending"
        secs = compute_seconds_remaining(r["expires_at"]) if status == "Pending" else 0
        rx_req = infer_rx_required(r["med_name"], r["salt_composition"], r["rx_required"])
        item = {
            "reservation_id": r["reservation_id"],
            "pickup_code": r["pickup_code"] or f"MF-{1000 + (int(r['reservation_id']) * 7919) % 9000}",
            "customer_name": r["customer_name"] or "",
            "quantity": int(r["quantity"] or 1),
            "status": status,
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
            "seconds_remaining": secs,
            "med_id": r["med_id"],
            "med_name": r["med_name"],
            "salt_composition": r["salt_composition"] or "",
            "price": float(r["price"] or 0.0),
            "total_price": round(float(r["price"] or 0.0) * int(r["quantity"] or 1), 2),
            "rx_required": rx_req,
            "shop_id": r["shop_id"],
            "shop_name": r["shop_name"],
            "city": r["city"] or "",
            "lat": r["lat"],
            "lng": r["lng"],
            "shop_phone": r["shop_phone"] or "",
            "opening_hours": r["opening_hours"] or "",
        }
        if status == "Pending":
            pending_meds.append({"med_name": r["med_name"], "salt_composition": r["salt_composition"]})
        holds.append(item)

    safety_warnings = analyze_medication_safety(pending_meds)
    active_count = sum(1 for h in holds if h["status"] == "Pending")

    return jsonify({
        "success": True,
        "active_count": active_count,
        "holds": holds[:20],
        "safety_warnings": safety_warnings,
    })


@app.route("/api/my-holds/<int:res_id>/cancel", methods=["POST"])
def api_cancel_my_hold(res_id):
    data = request.get_json(silent=True) or {}
    phone = str(data.get("phone") or "").strip()
    norm_phone = normalize_phone_digits(phone)
    if len(norm_phone) < 7:
        return jsonify({"success": False, "error": "Phone verification required to cancel hold."}), 400

    db = get_db()
    row = db.execute(
        "SELECT id, customer_phone, status FROM reservations WHERE id = ?",
        (res_id,),
    ).fetchone()
    if not row or normalize_phone_digits(row["customer_phone"]) != norm_phone:
        return jsonify({"success": False, "error": "Hold not found for this phone number."}), 404

    if row["status"] != "Pending":
        return jsonify({"success": False, "error": f"Hold is already {row['status']}."}), 400

    db.execute("UPDATE reservations SET status = 'Cancelled' WHERE id = ?", (res_id,))
    db.commit()
    return jsonify({"success": True, "message": "Hold cancelled and units released back to pharmacy inventory."})


# --- AUTHENTICATION & SHOPKEEPER DASHBOARD --- #

@app.route("/register", methods=["GET", "POST"])
def register():
    prefill = {
        "name": request.args.get("name", "").strip(),
        "city": request.args.get("city", "").strip(),
        "lat": request.args.get("lat", "").strip(),
        "lng": request.args.get("lng", "").strip(),
        "phone": request.args.get("phone", "").strip(),
        "opening_hours": request.args.get("hours", "").strip(),
    }

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        password = request.form.get("password", "").strip()
        license_number = request.form.get("license_number", "").strip()
        phone = request.form.get("phone", "").strip()
        opening_hours = request.form.get("opening_hours", "").strip()
        city = request.form.get("city", "").strip()
        raw_lat = request.form.get("lat", "").strip()
        raw_lng = request.form.get("lng", "").strip()

        lat_val, lng_val = None, None
        if raw_lat and raw_lng:
            try:
                p_lat, p_lng = float(raw_lat), float(raw_lng)
                if -90.0 <= p_lat <= 90.0 and -180.0 <= p_lng <= 180.0:
                    lat_val, lng_val = p_lat, p_lng
            except ValueError:
                pass

        raw_license = request.files.get("license_image")
        raw_gst = request.files.get("gst_certificate")
        raw_photo = request.files.get("shop_photo")

        if raw_gst and raw_gst.filename and not is_allowed_file(raw_gst.filename):
            return render_template("register.html", error="GST certificate must be an image or PDF file.", prefill=prefill)

        license_file = save_file(raw_license)
        gst_file = save_file(raw_gst)
        photo_file = save_file(raw_photo)

        if name and password and license_number and license_file and photo_file:
            db = get_db()
            existing = db.execute("SELECT id FROM shops WHERE LOWER(name) = LOWER(?)", (name,)).fetchone()
            if existing:
                return render_template("register.html", error="Shop name already registered.", prefill=prefill)

            hashed_pw = generate_password_hash(password)
            try:
                cur = db.cursor()
                cur.execute("""
                    INSERT INTO shops (
                        name, city, lat, lng, password, license_number, license_image, gst_certificate,
                        shop_photo, phone, opening_hours, status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending')
                """, (name, city, lat_val, lng_val, hashed_pw, license_number, license_file, gst_file, photo_file, phone, opening_hours))
                db.commit()
                session["shop_id"] = cur.lastrowid
                return redirect("/dashboard")
            except Exception:
                return render_template("register.html", error="Shop name already registered.", prefill=prefill)

        return render_template(
            "register.html",
            error="Please fill in all required fields and upload valid image files (.png, .jpg, .jpeg, .webp).",
            prefill=prefill,
        )

    return render_template("register.html", prefill=prefill)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        db = get_db()
        candidates = db.execute("SELECT * FROM shops WHERE name = ? ORDER BY id DESC", (username,)).fetchall()
        if not candidates:
            candidates = db.execute(
                "SELECT * FROM shops WHERE LOWER(name) = LOWER(?) ORDER BY id DESC",
                (username,),
            ).fetchall()

        for shop in candidates:
            pw_matches, needs_rehash = verify_shop_password(shop["password"], password)
            if pw_matches:
                if needs_rehash:
                    db.execute(
                        "UPDATE shops SET password = ? WHERE id = ?",
                        (generate_password_hash(password), shop["id"]),
                    )
                    db.commit()
                session["shop_id"] = shop["id"]
                return redirect("/dashboard")

        return render_template("login.html", error="Invalid Shop Name or Password.")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("shop_id", None)
    return redirect("/")


def _compute_dashboard_kpis(items, reservations):
    total_skus = len(items)
    low_stock_count = 0
    expired_count = 0
    for item in items:
        avail = max(0, int(item["stock_quantity"] or 0) - int(item["active_holds"] or 0))
        if avail <= 5:
            low_stock_count += 1
        if is_batch_expired(item["expiry_date"]):
            expired_count += 1

    active_holds_count = sum(1 for r in reservations if (r["status"] or "Pending") == "Pending")
    completed_count = sum(1 for r in reservations if r["status"] == "Completed")
    return {
        "total_skus": total_skus,
        "low_stock_count": low_stock_count,
        "expired_count": expired_count,
        "active_holds_count": active_holds_count,
        "completed_count": completed_count,
    }


@app.route("/dashboard", methods=["GET", "POST"])
def dashboard():
    if "shop_id" not in session:
        return redirect("/login")

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (session["shop_id"],)).fetchone()
    if not shop:
        session.pop("shop_id", None)
        return redirect("/login")

    expire_stale_reservations(db)

    if request.method == "POST":
        med_name = request.form.get("med_name", "").strip()
        salt_composition = request.form.get("salt_composition", "").strip()
        price = max(0.0, request.form.get("price", type=float, default=0.0))
        stock_quantity = max(0, request.form.get("stock_quantity", type=int, default=1))
        dosage = request.form.get("dosage", "").strip()
        expiry_date = request.form.get("expiry_date", "").strip()[:10]
        rx_flag = 1 if request.form.get("rx_required") in ("1", "on", "true", "yes") else 0
        if not rx_flag and infer_rx_required(med_name, salt_composition, 0):
            rx_flag = 1

        if med_name:
            db.execute("""
                INSERT INTO inventory (
                    shop_id, med_name, salt_composition, price, stock_quantity, dosage, rx_required, expiry_date
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (session["shop_id"], med_name, salt_composition, price, stock_quantity, dosage, rx_flag, expiry_date))
            db.commit()
            return redirect("/dashboard")

    raw_items = db.execute("""
        SELECT
            i.*,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        WHERE i.shop_id = ?
        ORDER BY i.id DESC
    """, (session["shop_id"],)).fetchall()

    items = []
    for row in raw_items:
        d = dict(row)
        d["is_expired"] = is_batch_expired(d.get("expiry_date"))
        d["rx_effective"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        items.append(d)

    reservations = db.execute("""
        SELECT
            r.id,
            r.customer_phone,
            r.customer_name,
            COALESCE(r.quantity, 1) AS quantity,
            COALESCE(r.status, 'Pending') AS status,
            r.pickup_code,
            r.created_at,
            r.expires_at,
            i.med_name
        FROM reservations r
        JOIN inventory i ON r.inventory_id = i.id
        WHERE i.shop_id = ?
        ORDER BY
            CASE WHEN COALESCE(r.status, 'Pending') = 'Pending' THEN 0 ELSE 1 END,
            r.id DESC
    """, (session["shop_id"],)).fetchall()

    kpi = _compute_dashboard_kpis(items, reservations)
    csv_notice = session.pop("csv_notice", None)

    return render_template(
        "dashboard.html",
        items=items,
        shop=shop,
        reservations=reservations,
        kpi=kpi,
        csv_notice=csv_notice,
    )


@app.route("/api/dashboard/summary")
def api_dashboard_summary():
    if "shop_id" not in session:
        return jsonify({"authenticated": False}), 401

    db = get_db()
    expire_stale_reservations(db)
    raw_items = db.execute("""
        SELECT
            i.*,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        WHERE i.shop_id = ?
    """, (session["shop_id"],)).fetchall()
    items = [dict(r) for r in raw_items]

    reservations = db.execute("""
        SELECT
            r.id,
            r.customer_phone,
            r.customer_name,
            COALESCE(r.quantity, 1) AS quantity,
            COALESCE(r.status, 'Pending') AS status,
            r.pickup_code,
            r.created_at,
            r.expires_at,
            i.med_name
        FROM reservations r
        JOIN inventory i ON r.inventory_id = i.id
        WHERE i.shop_id = ?
        ORDER BY
            CASE WHEN COALESCE(r.status, 'Pending') = 'Pending' THEN 0 ELSE 1 END,
            r.id DESC
        LIMIT 25
    """, (session["shop_id"],)).fetchall()

    kpi = _compute_dashboard_kpis(items, reservations)
    pending_list = []
    for r in reservations:
        if (r["status"] or "Pending") == "Pending":
            pending_list.append({
                "id": r["id"],
                "med_name": r["med_name"],
                "quantity": int(r["quantity"] or 1),
                "customer_name": r["customer_name"] or "",
                "customer_phone": r["customer_phone"] or "",
                "pickup_code": r["pickup_code"] or f"MF-{1000 + (int(r['id']) * 7919) % 9000}",
                "expires_at": r["expires_at"] or "",
            })

    return jsonify({
        "authenticated": True,
        "kpi": kpi,
        "pending_holds": pending_list,
    })


@app.route("/inventory/<int:med_id>/adjust_stock", methods=["POST"])
def adjust_medicine_stock(med_id):
    if "shop_id" not in session:
        if request.is_json or request.headers.get("Accept") == "application/json":
            return jsonify({"ok": False, "error": "Authentication required"}), 401
        return redirect("/login")

    payload = request.get_json(silent=True) or {}
    raw_delta = payload.get("delta") if "delta" in payload else request.form.get("delta", "0")
    try:
        delta = int(raw_delta)
    except (TypeError, ValueError):
        delta = 0

    db = get_db()
    row = db.execute("""
        SELECT
            i.id,
            i.stock_quantity,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        WHERE i.id = ? AND i.shop_id = ?
    """, (med_id, session["shop_id"])).fetchone()

    if not row:
        if request.is_json or request.headers.get("Accept") == "application/json":
            return jsonify({"ok": False, "error": "Medicine not found"}), 404
        return redirect("/dashboard")

    new_stock = max(0, int(row["stock_quantity"] or 0) + delta)
    db.execute(
        "UPDATE inventory SET stock_quantity = ? WHERE id = ? AND shop_id = ?",
        (new_stock, med_id, session["shop_id"]),
    )
    db.commit()

    avail = max(0, new_stock - int(row["active_holds"] or 0))
    if request.is_json or "application/json" in (request.headers.get("Accept") or ""):
        return jsonify({
            "ok": True,
            "med_id": med_id,
            "stock_quantity": new_stock,
            "active_holds": int(row["active_holds"] or 0),
            "available_quantity": avail,
            "low_stock": avail <= 5,
        })
    return redirect("/dashboard")


@app.route("/dashboard/export_csv")
def export_inventory_csv():
    if "shop_id" not in session:
        return redirect("/login")

    db = get_db()
    rows = db.execute("""
        SELECT med_name, salt_composition, dosage, price, stock_quantity, rx_required, expiry_date
        FROM inventory
        WHERE shop_id = ?
        ORDER BY med_name ASC
    """, (session["shop_id"],)).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "med_name",
        "salt_composition",
        "dosage",
        "price",
        "stock_quantity",
        "rx_required",
        "expiry_date",
    ])
    for r in rows:
        writer.writerow([
            r["med_name"] or "",
            r["salt_composition"] or "",
            r["dosage"] or "",
            r["price"] if r["price"] is not None else 0.0,
            r["stock_quantity"] if r["stock_quantity"] is not None else 0,
            1 if infer_rx_required(r["med_name"], r["salt_composition"], r["rx_required"]) else 0,
            r["expiry_date"] or "",
        ])

    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=medfinder_inventory.csv"},
    )


@app.route("/dashboard/import_csv", methods=["POST"])
def import_inventory_csv():
    if "shop_id" not in session:
        return redirect("/login")

    upload = request.files.get("csv_file")
    if not upload or not upload.filename:
        session["csv_notice"] = "Please choose a .csv file to upload."
        return redirect("/dashboard")

    try:
        raw_text = upload.stream.read().decode("utf-8-sig", errors="replace")
    except Exception:
        session["csv_notice"] = "Could not read CSV file encoding."
        return redirect("/dashboard")

    reader = csv.DictReader(io.StringIO(raw_text))
    db = get_db()
    inserted = 0
    updated = 0

    for row in reader:
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        med_name = norm.get("med_name") or norm.get("medicine") or norm.get("name") or ""
        if not med_name:
            continue
        salt = norm.get("salt_composition") or norm.get("salt") or norm.get("generic") or ""
        dosage = norm.get("dosage") or ""
        try:
            price = max(0.0, float(norm.get("price") or 0.0))
        except ValueError:
            price = 0.0
        try:
            stock_qty = max(0, int(float(norm.get("stock_quantity") or norm.get("stock") or 0)))
        except ValueError:
            stock_qty = 0
        rx_raw = (norm.get("rx_required") or norm.get("rx") or "").lower()
        rx_flag = 1 if rx_raw in ("1", "true", "yes", "y", "rx", "h") else 0
        if not rx_flag and infer_rx_required(med_name, salt, 0):
            rx_flag = 1
        expiry_date = (norm.get("expiry_date") or norm.get("expiry") or "")[:10]

        existing = db.execute(
            "SELECT id FROM inventory WHERE shop_id = ? AND LOWER(med_name) = LOWER(?)",
            (session["shop_id"], med_name),
        ).fetchone()
        if existing:
            db.execute("""
                UPDATE inventory
                SET salt_composition = ?, dosage = ?, price = ?, stock_quantity = ?, rx_required = ?, expiry_date = ?
                WHERE id = ? AND shop_id = ?
            """, (salt, dosage, price, stock_qty, rx_flag, expiry_date, existing["id"], session["shop_id"]))
            updated += 1
        else:
            db.execute("""
                INSERT INTO inventory (
                    shop_id, med_name, salt_composition, price, stock_quantity, dosage, rx_required, expiry_date
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (session["shop_id"], med_name, salt, price, stock_qty, dosage, rx_flag, expiry_date))
            inserted += 1

    db.commit()
    session["csv_notice"] = f"CSV sync complete: {inserted} added, {updated} updated."
    return redirect("/dashboard")


@app.route("/dashboard/import_catalog_pack", methods=["POST"])
def import_catalog_pack():
    if "shop_id" not in session:
        return redirect("/login")

    pack_type = request.form.get("pack_type", "branded").strip().lower()
    is_gen_pack = pack_type in ("generic", "janaushadhi")
    pack_limit = max(1, min(50, request.form.get("limit", type=int, default=25)))
    default_stock = max(1, min(200, request.form.get("default_stock", type=int, default=20)))
    db = get_db()

    if is_gen_pack:
        rows = db.execute("""
            SELECT med_name, salt_composition, pack_size, mrp, rx_required
            FROM medicine_catalog
            WHERE is_generic = 1 AND mrp > 0
            ORDER BY id ASC
            LIMIT ?
        """, (pack_limit,)).fetchall()
    else:
        rows = db.execute("""
            SELECT med_name, salt_composition, pack_size, mrp, rx_required
            FROM medicine_catalog
            WHERE is_generic = 0 AND mrp > 0
            ORDER BY id ASC
            LIMIT ?
        """, (pack_limit,)).fetchall()

    added = 0
    for r in rows:
        existing = db.execute(
            "SELECT id FROM inventory WHERE shop_id = ? AND LOWER(med_name) = LOWER(?)",
            (session["shop_id"], r["med_name"]),
        ).fetchone()
        if existing:
            continue
        db.execute("""
            INSERT INTO inventory (
                shop_id, med_name, salt_composition, price, stock_quantity, dosage, rx_required, expiry_date
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, '2028-12-31')
        """, (
            session["shop_id"],
            r["med_name"],
            r["salt_composition"] or "",
            round(float(r["mrp"] or 0.0), 2),
            default_stock,
            r["pack_size"] or "",
            1 if infer_rx_required(r["med_name"], r["salt_composition"], r["rx_required"]) else 0,
        ))
        added += 1

    db.commit()
    label = "PMBJP Jan Aushadhi Generic" if is_gen_pack else "Indian Branded"
    session["csv_notice"] = f"Imported {added} real {label} medicines from the catalog ({default_stock} units each)."
    return redirect("/dashboard")


@app.route("/update_location", methods=["POST"])
def update_location():
    if "shop_id" not in session:
        return redirect("/login")

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (session["shop_id"],)).fetchone()
    if not shop:
        session.pop("shop_id", None)
        return redirect("/login")

    raw_lat = request.form.get("lat", "").strip()
    raw_lng = request.form.get("lng", "").strip()
    city = request.form.get("city", "").strip() or (shop["city"] or "")
    phone = request.form.get("phone", shop["phone"] or "").strip()
    opening_hours = request.form.get("opening_hours", shop["opening_hours"] or "").strip()

    lat_val = shop["lat"]
    lng_val = shop["lng"]
    if raw_lat and raw_lng:
        try:
            parsed_lat = float(raw_lat)
            parsed_lng = float(raw_lng)
            if -90.0 <= parsed_lat <= 90.0 and -180.0 <= parsed_lng <= 180.0:
                lat_val = parsed_lat
                lng_val = parsed_lng
        except ValueError:
            pass

    db.execute(
        "UPDATE shops SET lat = ?, lng = ?, city = ?, phone = ?, opening_hours = ? WHERE id = ?",
        (lat_val, lng_val, city, phone, opening_hours, session["shop_id"]),
    )
    db.commit()
    return redirect("/dashboard")


@app.route("/update_medicine/<int:med_id>", methods=["POST"])
def update_medicine(med_id):
    if "shop_id" not in session:
        return redirect("/login")

    med_name = request.form.get("med_name", "").strip()
    salt_composition = request.form.get("salt_composition", "").strip()
    dosage = request.form.get("dosage", "").strip()
    price = max(0.0, request.form.get("price", type=float, default=0.0))
    stock_quantity = max(0, request.form.get("stock_quantity", type=int, default=0))
    expiry_date = request.form.get("expiry_date", "").strip()[:10]
    has_rx_field = "rx_required" in request.form or "rx_present" in request.form
    rx_flag = 1 if request.form.get("rx_required") in ("1", "on", "true", "yes") else 0

    db = get_db()
    if med_name:
        if has_rx_field:
            db.execute("""
                UPDATE inventory
                SET med_name = ?, salt_composition = ?, dosage = ?, price = ?, stock_quantity = ?,
                    rx_required = ?, expiry_date = ?
                WHERE id = ? AND shop_id = ?
            """, (med_name, salt_composition, dosage, price, stock_quantity, rx_flag, expiry_date, med_id, session["shop_id"]))
        else:
            db.execute("""
                UPDATE inventory
                SET med_name = ?, salt_composition = ?, dosage = ?, price = ?, stock_quantity = ?
                WHERE id = ? AND shop_id = ?
            """, (med_name, salt_composition, dosage, price, stock_quantity, med_id, session["shop_id"]))
    else:
        db.execute("""
            UPDATE inventory
            SET price = ?, stock_quantity = ?
            WHERE id = ? AND shop_id = ?
        """, (price, stock_quantity, med_id, session["shop_id"]))
    db.commit()
    return redirect("/dashboard")


@app.route("/delete_medicine/<int:med_id>", methods=["POST"])
def delete_medicine(med_id):
    if "shop_id" not in session:
        return redirect("/login")

    db = get_db()
    db.execute("DELETE FROM inventory WHERE id = ? AND shop_id = ?", (med_id, session["shop_id"]))
    db.commit()
    return redirect("/dashboard")


@app.route("/reservation/<int:res_id>/<action>", methods=["POST"])
def update_reservation_status(res_id, action):
    if "shop_id" not in session:
        return redirect("/login")

    if action not in ("complete", "cancel"):
        return redirect("/dashboard")

    db = get_db()
    res_row = db.execute("""
        SELECT r.id, r.inventory_id, COALESCE(r.quantity, 1) AS quantity, COALESCE(r.status, 'Pending') AS status
        FROM reservations r
        JOIN inventory i ON r.inventory_id = i.id
        WHERE r.id = ? AND i.shop_id = ?
    """, (res_id, session["shop_id"])).fetchone()

    if res_row and res_row["status"] == "Pending":
        if action == "complete":
            db.execute(
                "UPDATE inventory SET stock_quantity = MAX(0, COALESCE(stock_quantity, 0) - ?) WHERE id = ?",
                (res_row["quantity"], res_row["inventory_id"]),
            )
            db.execute("UPDATE reservations SET status = 'Completed' WHERE id = ?", (res_id,))
        elif action == "cancel":
            db.execute("UPDATE reservations SET status = 'Cancelled' WHERE id = ?", (res_id,))
        db.commit()

    return redirect("/dashboard")


# --- ADMIN ROUTING --- #

@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        if username == ADMIN_USERNAME and check_password_hash(ADMIN_PASSWORD_HASH, password):
            session["admin"] = True
            return redirect("/admin/dashboard")

        return render_template("admin.html", error="Invalid admin credentials.")

    return render_template("admin.html")


@app.route("/admin/dashboard")
def admin_dashboard():
    if not session.get("admin"):
        return redirect("/admin")

    db = get_db()
    pending = db.execute("SELECT * FROM shops WHERE status = 'Pending' ORDER BY id DESC").fetchall()
    verified = db.execute("SELECT * FROM shops WHERE status = 'Verified' ORDER BY id DESC").fetchall()
    rejected = db.execute("SELECT * FROM shops WHERE status = 'Rejected' ORDER BY id DESC").fetchall()

    upload_dir = app.config["UPLOAD_FOLDER"]
    existing_uploads = set(os.listdir(upload_dir)) if os.path.isdir(upload_dir) else set()

    return render_template(
        "admin_dashboard.html",
        pending=pending,
        verified=verified,
        rejected=rejected,
        existing_uploads=existing_uploads,
    )


@app.route("/approve/<int:shop_id>", methods=["GET", "POST"])
def approve(shop_id):
    if not session.get("admin"):
        return redirect("/admin")
    db = get_db()
    db.execute("UPDATE shops SET status = 'Verified' WHERE id = ?", (shop_id,))
    db.commit()
    return redirect("/admin/dashboard")


@app.route("/reject/<int:shop_id>", methods=["GET", "POST"])
def reject(shop_id):
    if not session.get("admin"):
        return redirect("/admin")
    db = get_db()
    db.execute("UPDATE shops SET status = 'Rejected' WHERE id = ?", (shop_id,))
    db.commit()
    return redirect("/admin/dashboard")


@app.route("/pending/<int:shop_id>", methods=["GET", "POST"])
def mark_pending(shop_id):
    if not session.get("admin"):
        return redirect("/admin")
    db = get_db()
    db.execute("UPDATE shops SET status = 'Pending' WHERE id = ?", (shop_id,))
    db.commit()
    return redirect("/admin/dashboard")


@app.route("/admin/logout")
def admin_logout():
    session.pop("admin", None)
    return redirect("/admin")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
