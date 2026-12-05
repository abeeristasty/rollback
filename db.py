"""Storage. Postgres when DATABASE_URL is set (Railway, Neon, Supabase...), otherwise a
SQLite file in STATE_DIR for local use. Every business (org) has its own users, fleet and
trips; all queries take an org_id so one business never sees another's data.

Trips are never hard-deleted and every edit keeps the previous version in trip_history,
so the log can show it was kept as you went, not rewritten at tax time.
"""

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from flask import g

STATE_DIR = Path(os.environ.get("STATE_DIR") or Path(__file__).parent / "data")
DB_PATH = STATE_DIR / "rollback.sqlite3"
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
# Some hosts still hand out postgres:// URLs; the driver wants postgresql://.
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
IS_PG = DATABASE_URL.startswith("postgresql://")

if IS_PG:
    import psycopg
    from psycopg.rows import dict_row

PK = "BIGSERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY"
FLOAT = "DOUBLE PRECISION" if IS_PG else "REAL"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS orgs (
    id         {PK},
    name       TEXT NOT NULL,
    onboarded  INTEGER NOT NULL DEFAULT 0,
    is_demo    INTEGER NOT NULL DEFAULT 0,
    legal_name TEXT NOT NULL DEFAULT '',
    owner_name TEXT NOT NULL DEFAULT '',
    address    TEXT NOT NULL DEFAULT '',
    ai_provider TEXT NOT NULL DEFAULT '',
    ai_key_enc  TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id            {PK},
    org_id        BIGINT NOT NULL REFERENCES orgs(id),
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'owner',
    created_at    TEXT NOT NULL,
    last_login_at TEXT,
    email_verified_at TEXT
);

CREATE TABLE IF NOT EXISTS vehicles (
    id                     {PK},
    org_id                 BIGINT NOT NULL REFERENCES orgs(id),
    name                   TEXT NOT NULL,
    vin                    TEXT NOT NULL DEFAULT '',
    make                   TEXT NOT NULL DEFAULT '',
    model                  TEXT NOT NULL DEFAULT '',
    model_year             TEXT NOT NULL DEFAULT '',
    body_class             TEXT NOT NULL DEFAULT '',
    gvwr                   TEXT NOT NULL DEFAULT '',
    plate                  TEXT NOT NULL DEFAULT '',
    kind                   TEXT NOT NULL DEFAULT 'van',
    gross_weight_lbs       INTEGER,
    agricultural           INTEGER NOT NULL DEFAULT 0,
    placed_in_service      TEXT,
    personal_use_off_duty  INTEGER NOT NULL DEFAULT 0,
    used_by_owner          INTEGER NOT NULL DEFAULT 0,
    other_vehicle_personal INTEGER NOT NULL DEFAULT 1,
    active                 INTEGER NOT NULL DEFAULT 1,
    created_at             TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS vehicles_org_vin ON vehicles(org_id, vin) WHERE vin != '';

CREATE TABLE IF NOT EXISTS vehicle_years (
    vehicle_id      BIGINT NOT NULL REFERENCES vehicles(id),
    year            INTEGER NOT NULL,
    start_odometer  INTEGER,
    end_odometer    INTEGER,
    PRIMARY KEY (vehicle_id, year)
);

CREATE TABLE IF NOT EXISTS trips (
    id              {PK},
    org_id          BIGINT NOT NULL REFERENCES orgs(id),
    vehicle_id      BIGINT NOT NULL REFERENCES vehicles(id),
    driver          TEXT NOT NULL,
    trip_date       TEXT NOT NULL,
    kind            TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'completed',
    miles           {FLOAT} NOT NULL DEFAULT 0,
    miles_source    TEXT NOT NULL DEFAULT 'odometer',
    route_miles     {FLOAT},
    start_odometer  INTEGER,
    end_odometer    INTEGER,
    origin          TEXT NOT NULL,
    destination     TEXT NOT NULL,
    origin_lat {FLOAT}, origin_lng {FLOAT}, dest_lat {FLOAT}, dest_lng {FLOAT},
    purpose         TEXT NOT NULL DEFAULT '',
    tolls_parking_cents INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    completed_at    TEXT,
    deleted_at      TEXT
);
CREATE INDEX IF NOT EXISTS trips_org_date ON trips(org_id, trip_date);

CREATE TABLE IF NOT EXISTS trip_history (
    id         {PK},
    trip_id    BIGINT NOT NULL REFERENCES trips(id),
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    action     TEXT NOT NULL,
    before     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS report_details (
    id         {PK},
    org_id     BIGINT NOT NULL REFERENCES orgs(id),
    year       INTEGER NOT NULL,
    data       TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (org_id, year)
);

CREATE TABLE IF NOT EXISTS ai_reports (
    id         {PK},
    org_id     BIGINT NOT NULL REFERENCES orgs(id),
    year       INTEGER NOT NULL,
    provider   TEXT NOT NULL,
    model      TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

KINDS = ["business", "commuting", "personal"]
VEHICLE_KINDS = ["car", "van", "light truck", "heavy truck"]
SOURCES = {"odometer": "odometer", "route": "map route"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect():
    if IS_PG:
        return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_exc=None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def _sql(sql: str) -> str:
    return sql.replace("?", "%s") if IS_PG else sql


def init_db() -> None:
    conn = connect()
    try:
        if IS_PG:
            with conn.cursor() as cur:
                for stmt in filter(str.strip, SCHEMA.split(";")):
                    cur.execute(stmt)
            conn.commit()
        else:
            conn.executescript(SCHEMA)
            conn.commit()
        _migrate(conn)
    finally:
        conn.close()


def _has_column(conn, table: str, column: str) -> bool:
    if IS_PG:
        return bool(conn.execute("SELECT 1 FROM information_schema.columns WHERE table_name = %s AND column_name = %s",
                                 (table, column)).fetchone())
    return any(r[1] == column for r in conn.execute(f"PRAGMA table_info({table})"))


def _migrate(conn) -> None:
    """Add columns that older databases don't have yet."""
    if not _has_column(conn, "users", "email_verified_at"):
        conn.execute("ALTER TABLE users ADD COLUMN email_verified_at TEXT")
        # Accounts made before email verification existed count as verified.
        conn.execute("UPDATE users SET email_verified_at = created_at")
        conn.commit()


def _safely(fn):
    """Roll back on any error, so one failed statement doesn't leave a Postgres
    connection stuck in an aborted transaction."""
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            try:
                get_db().rollback()
            except Exception:
                pass
            raise
    return wrapped


@_safely
def q(sql: str, args=(), one: bool = False):
    conn = get_db()
    cur = conn.execute(_sql(sql), tuple(args))
    rows = cur.fetchone() if one else cur.fetchall()
    if IS_PG:
        conn.commit()  # end the read transaction; keeps pooled connections clean
    return rows


@_safely
def run(sql: str, args=()) -> None:
    conn = get_db()
    conn.execute(_sql(sql), tuple(args))
    conn.commit()


@_safely
def insert(sql: str, args=()) -> int:
    """INSERT and return the new row's id."""
    conn = get_db()
    if IS_PG:
        row = conn.execute(_sql(sql) + " RETURNING id", tuple(args)).fetchone()
        conn.commit()
        return row["id"]
    cur = conn.execute(sql, tuple(args))
    conn.commit()
    return cur.lastrowid


# ---------- orgs and users ----------

def create_org(name: str, is_demo: bool = False) -> int:
    return insert("INSERT INTO orgs(name, is_demo, created_at) VALUES(?, ?, ?)", (name, int(is_demo), now()))


def org(org_id: int):
    return q("SELECT * FROM orgs WHERE id = ?", (org_id,), one=True)


ORG_FIELDS = {"name", "onboarded", "legal_name", "owner_name", "address", "ai_provider", "ai_key_enc"}


def update_org(org_id: int, **fields) -> None:
    bad = set(fields) - ORG_FIELDS
    if bad:
        raise ValueError(f"unknown org fields: {bad}")
    cols = ", ".join(f"{k} = ?" for k in fields)
    run(f"UPDATE orgs SET {cols} WHERE id = ?", (*fields.values(), org_id))


def create_user(org_id: int, email: str, password_hash: str, role: str = "owner") -> int:
    return insert("INSERT INTO users(org_id, email, password_hash, role, created_at) VALUES(?,?,?,?,?)",
                  (org_id, email.strip().lower(), password_hash, role, now()))


def user_by_email(email: str):
    return q("SELECT * FROM users WHERE email = ?", (email.strip().lower(),), one=True)


def set_password(user_id: int, password_hash: str) -> None:
    run("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))


def user(user_id: int):
    return q("SELECT * FROM users WHERE id = ?", (user_id,), one=True)


def mark_verified(user_id: int) -> None:
    run("UPDATE users SET email_verified_at = ? WHERE id = ? AND email_verified_at IS NULL", (now(), user_id))


def touch_login(user_id: int) -> None:
    run("UPDATE users SET last_login_at = ? WHERE id = ?", (now(), user_id))


def demo_org():
    return q("SELECT * FROM orgs WHERE is_demo = 1 ORDER BY id LIMIT 1", one=True)


# ---------- vehicles ----------

VEHICLE_COLS = ["name", "vin", "make", "model", "model_year", "body_class", "gvwr", "plate", "kind",
                "gross_weight_lbs", "agricultural", "placed_in_service", "personal_use_off_duty",
                "used_by_owner", "other_vehicle_personal", "active"]
_TEXT_DEFAULTS = {"vin", "make", "model", "model_year", "body_class", "gvwr", "plate"}


def vehicles(org_id: int, include_inactive: bool = False):
    sql = "SELECT * FROM vehicles WHERE org_id = ?" + ("" if include_inactive else " AND active = 1")
    return q(sql + " ORDER BY name", (org_id,))


def vehicle(org_id: int, vehicle_id: int):
    return q("SELECT * FROM vehicles WHERE id = ? AND org_id = ?", (vehicle_id, org_id), one=True)


def vehicle_by_vin(org_id: int, vin: str):
    return q("SELECT * FROM vehicles WHERE org_id = ? AND vin = ?", (org_id, vin), one=True)


def save_vehicle(org_id: int, data: dict, vehicle_id: int | None = None) -> int:
    full = {c: data.get(c, "" if c in _TEXT_DEFAULTS else None) for c in VEHICLE_COLS}
    for c in _TEXT_DEFAULTS:
        full[c] = full[c] or ""
    for c in ("agricultural", "personal_use_off_duty", "used_by_owner"):
        full[c] = full[c] or 0
    full["other_vehicle_personal"] = 1 if full["other_vehicle_personal"] is None else full["other_vehicle_personal"]
    full["active"] = 1 if full["active"] is None else full["active"]
    full["kind"] = full["kind"] or "van"
    vals = [full[c] for c in VEHICLE_COLS]
    if vehicle_id is None:
        return insert(f"INSERT INTO vehicles(org_id, {', '.join(VEHICLE_COLS)}, created_at) "
                      f"VALUES(?, {', '.join('?' * len(VEHICLE_COLS))}, ?)", (org_id, *vals, now()))
    run(f"UPDATE vehicles SET {', '.join(c + ' = ?' for c in VEHICLE_COLS)} WHERE id = ? AND org_id = ?",
        (*vals, vehicle_id, org_id))
    return vehicle_id


def vehicle_year(vehicle_id: int, year: int):
    return q("SELECT * FROM vehicle_years WHERE vehicle_id = ? AND year = ?", (vehicle_id, year), one=True)


def save_vehicle_year(vehicle_id: int, year: int, start, end) -> None:
    run("INSERT INTO vehicle_years(vehicle_id, year, start_odometer, end_odometer) VALUES(?,?,?,?) "
        "ON CONFLICT(vehicle_id, year) DO UPDATE SET start_odometer = excluded.start_odometer, "
        "end_odometer = excluded.end_odometer", (vehicle_id, year, start, end))


def last_odometer(vehicle_id: int):
    a = q("SELECT MAX(end_odometer) AS r FROM trips WHERE vehicle_id = ? AND deleted_at IS NULL",
          (vehicle_id,), one=True)["r"]
    b = q("SELECT MAX(COALESCE(end_odometer, start_odometer)) AS r FROM vehicle_years WHERE vehicle_id = ?",
          (vehicle_id,), one=True)["r"]
    vals = [x for x in (a, b) if x is not None]
    return max(vals) if vals else None


# ---------- trips ----------

def trips(org_id: int, year: int | None = None, vehicle_id: int | None = None, status: str | None = "completed",
          limit: int | None = None):
    sql = ("SELECT t.*, v.name AS vehicle_name, v.plate AS vehicle_plate, v.vin AS vehicle_vin, v.kind AS vehicle_kind "
           "FROM trips t JOIN vehicles v ON v.id = t.vehicle_id "
           "WHERE t.org_id = ? AND t.deleted_at IS NULL")
    args: list = [org_id]
    if status:
        sql += " AND t.status = ?"
        args.append(status)
    if year:
        sql += " AND t.trip_date BETWEEN ? AND ?"
        args += [f"{year}-01-01", f"{year}-12-31"]
    if vehicle_id:
        sql += " AND t.vehicle_id = ?"
        args.append(vehicle_id)
    sql += " ORDER BY t.trip_date DESC, t.id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return q(sql, args)


def upcoming(org_id: int):
    return q("SELECT t.*, v.name AS vehicle_name, v.kind AS vehicle_kind FROM trips t "
             "JOIN vehicles v ON v.id = t.vehicle_id "
             "WHERE t.org_id = ? AND t.deleted_at IS NULL AND t.status = 'planned' "
             "ORDER BY t.trip_date, t.id", (org_id,))


def trip(org_id: int, trip_id: int):
    return q("SELECT t.*, v.name AS vehicle_name, v.kind AS vehicle_kind FROM trips t "
             "JOIN vehicles v ON v.id = t.vehicle_id "
             "WHERE t.id = ? AND t.org_id = ? AND t.deleted_at IS NULL", (trip_id, org_id), one=True)


def overlapping_trips(vehicle_id: int, start: int, end: int, exclude_id: int | None = None):
    return q("SELECT * FROM trips WHERE vehicle_id = ? AND deleted_at IS NULL AND id <> ? "
             "AND start_odometer IS NOT NULL AND start_odometer < ? AND end_odometer > ?",
             (vehicle_id, exclude_id or -1, end, start))


TRIP_COLS = ["vehicle_id", "trip_date", "kind", "status", "miles", "miles_source", "route_miles",
             "start_odometer", "end_odometer", "origin", "destination", "origin_lat", "origin_lng",
             "dest_lat", "dest_lng", "purpose", "tolls_parking_cents", "completed_at"]


def add_trip(org_id: int, data: dict, driver: str) -> int:
    full = {c: data.get(c) for c in TRIP_COLS}
    full["status"] = full["status"] or "completed"
    full["miles"] = full["miles"] or 0
    full["miles_source"] = full["miles_source"] or "odometer"
    full["tolls_parking_cents"] = full["tolls_parking_cents"] or 0
    full["purpose"] = full["purpose"] or ""
    if full["status"] == "completed" and not full["completed_at"]:
        full["completed_at"] = now()
    ts = now()
    return insert(f"INSERT INTO trips(org_id, {', '.join(TRIP_COLS)}, driver, created_at, updated_at) "
                  f"VALUES(?, {', '.join('?' * len(TRIP_COLS))}, ?, ?, ?)",
                  (org_id, *[full[c] for c in TRIP_COLS], driver, ts, ts))


def _snapshot(trip_id: int, user: str, action: str) -> None:
    before = dict(q("SELECT * FROM trips WHERE id = ?", (trip_id,), one=True))
    insert("INSERT INTO trip_history(trip_id, changed_by, changed_at, action, before) VALUES(?,?,?,?,?)",
           (trip_id, user, now(), action, json.dumps(before)))


def update_trip(org_id: int, trip_id: int, fields: dict, user: str, record: bool = True) -> None:
    """record=False for a scheduled trip being logged (it wasn't in the tax log yet)."""
    bad = set(fields) - set(TRIP_COLS)
    if bad:
        raise ValueError(f"unknown trip fields: {bad}")
    if record:
        _snapshot(trip_id, user, "edit")
    cols = ", ".join(f"{k} = ?" for k in fields)
    run(f"UPDATE trips SET {cols}, updated_at = ? WHERE id = ? AND org_id = ?",
        (*fields.values(), now(), trip_id, org_id))


def delete_trip(org_id: int, trip_id: int, user: str) -> None:
    _snapshot(trip_id, user, "delete")
    run("UPDATE trips SET deleted_at = ? WHERE id = ? AND org_id = ?", (now(), trip_id, org_id))


def trip_history(trip_id: int):
    return q("SELECT * FROM trip_history WHERE trip_id = ? ORDER BY changed_at", (trip_id,))


def edited_trip_ids(org_id: int, year: int) -> set[int]:
    rows = q("SELECT DISTINCT h.trip_id FROM trip_history h JOIN trips t ON t.id = h.trip_id "
             "WHERE h.action = 'edit' AND t.org_id = ? AND t.status = 'completed' "
             "AND t.trip_date BETWEEN ? AND ?", (org_id, f"{year}-01-01", f"{year}-12-31"))
    return {r["trip_id"] for r in rows}


def bulk_insert_trips(org_id: int, rows: list[dict], driver: str) -> None:
    """Fast path for seeding the demo (one transaction)."""
    ts = now()
    sql = _sql(f"INSERT INTO trips(org_id, {', '.join(TRIP_COLS)}, driver, created_at, updated_at) "
               f"VALUES(?, {', '.join('?' * len(TRIP_COLS))}, ?, ?, ?)")
    conn = get_db()
    params = [(org_id, *[r.get(c) for c in TRIP_COLS], driver, ts, ts) for r in rows]
    if IS_PG:
        with conn.cursor() as cur:
            cur.executemany(sql, params)
    else:
        conn.executemany(sql, params)
    conn.commit()


# ---------- AI reports ----------

def save_ai_report(org_id: int, year: int, provider: str, model: str, content: dict, user: str) -> int:
    return insert("INSERT INTO ai_reports(org_id, year, provider, model, content, created_by, created_at) "
                  "VALUES(?,?,?,?,?,?,?)", (org_id, year, provider, model, json.dumps(content), user, now()))


# Letter details: what the package's bracketed blanks ask for (taxpayer ID, IRS notice, signer).
REPORT_DETAIL_FIELDS = ["taxpayer_id", "notice_number", "notice_date", "irs_address", "signer_name", "signer_title",
                        "sign_date"]


def report_details(org_id: int, year: int) -> dict:
    row = q("SELECT data FROM report_details WHERE org_id = ? AND year = ?", (org_id, year), one=True)
    data = json.loads(row["data"]) if row else {}
    return {f: data.get(f, "") for f in REPORT_DETAIL_FIELDS}


def save_report_details(org_id: int, year: int, data: dict) -> None:
    clean = {f: str(data.get(f, "")).strip() for f in REPORT_DETAIL_FIELDS}
    run("INSERT INTO report_details(org_id, year, data, updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(org_id, year) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
        (org_id, year, json.dumps(clean), now()))


def latest_ai_report(org_id: int, year: int):
    row = q("SELECT * FROM ai_reports WHERE org_id = ? AND year = ? ORDER BY id DESC LIMIT 1", (org_id, year), one=True)
    if not row:
        return None
    r = dict(row)
    r["content"] = json.loads(r["content"])
    return r
