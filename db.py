"""SQLite storage. Every business (org) has its own users, fleet and trips; all queries
take an org_id so one business never sees another's data.

Trips are never hard-deleted and every edit keeps the previous version in trip_history,
so the log can show it was kept as you went, not rewritten at tax time.
"""

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from flask import g

# STATE_DIR (e.g. a mounted disk) holds the database and the local secret key; default ./data.
STATE_DIR = Path(os.environ.get("STATE_DIR") or Path(__file__).parent / "data")
DB_PATH = STATE_DIR / "mileage.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS orgs (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    onboarded  INTEGER NOT NULL DEFAULT 0,
    is_demo    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    org_id        INTEGER NOT NULL REFERENCES orgs(id),
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'owner',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vehicles (
    id                     INTEGER PRIMARY KEY,
    org_id                 INTEGER NOT NULL REFERENCES orgs(id),
    name                   TEXT NOT NULL,
    vin                    TEXT NOT NULL DEFAULT '',
    make                   TEXT NOT NULL DEFAULT '',
    model                  TEXT NOT NULL DEFAULT '',
    model_year             TEXT NOT NULL DEFAULT '',
    body_class             TEXT NOT NULL DEFAULT '',
    gvwr                   TEXT NOT NULL DEFAULT '',
    plate                  TEXT NOT NULL DEFAULT '',
    kind                   TEXT NOT NULL DEFAULT 'van',   -- car, van, light truck, heavy truck
    gross_weight_lbs       INTEGER,                       -- taxable gross weight, for Form 2290
    agricultural           INTEGER NOT NULL DEFAULT 0,
    placed_in_service      TEXT,                          -- Schedule C line 43
    personal_use_off_duty  INTEGER NOT NULL DEFAULT 0,    -- Sch C 45 / 4562 line 34
    used_by_owner          INTEGER NOT NULL DEFAULT 0,    -- 4562 line 35
    other_vehicle_personal INTEGER NOT NULL DEFAULT 1,    -- Sch C 46 / 4562 line 36
    active                 INTEGER NOT NULL DEFAULT 1,
    created_at             TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS vehicles_org_vin ON vehicles(org_id, vin) WHERE vin != '';

CREATE TABLE IF NOT EXISTS vehicle_years (
    vehicle_id      INTEGER NOT NULL REFERENCES vehicles(id),
    year            INTEGER NOT NULL,
    start_odometer  INTEGER,
    end_odometer    INTEGER,
    PRIMARY KEY (vehicle_id, year)
);

CREATE TABLE IF NOT EXISTS trips (
    id              INTEGER PRIMARY KEY,
    org_id          INTEGER NOT NULL REFERENCES orgs(id),
    vehicle_id      INTEGER NOT NULL REFERENCES vehicles(id),
    driver          TEXT NOT NULL,
    trip_date       TEXT NOT NULL,           -- YYYY-MM-DD
    kind            TEXT NOT NULL,           -- business, commuting, personal
    status          TEXT NOT NULL DEFAULT 'completed',  -- planned, driving, completed
    miles           REAL NOT NULL DEFAULT 0,
    miles_source    TEXT NOT NULL DEFAULT 'odometer',   -- odometer, gps, route
    route_miles     REAL,                    -- map estimate when planned
    start_odometer  INTEGER,
    end_odometer    INTEGER,
    origin          TEXT NOT NULL,
    destination     TEXT NOT NULL,
    origin_lat REAL, origin_lng REAL, dest_lat REAL, dest_lng REAL,
    track           TEXT,                    -- JSON [[lat, lng], ...] from live GPS
    purpose         TEXT NOT NULL DEFAULT '',
    tolls_parking_cents INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    completed_at    TEXT,
    deleted_at      TEXT
);
CREATE INDEX IF NOT EXISTS trips_org_date ON trips(org_id, trip_date);

CREATE TABLE IF NOT EXISTS trip_history (
    id         INTEGER PRIMARY KEY,
    trip_id    INTEGER NOT NULL REFERENCES trips(id),
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    action     TEXT NOT NULL,
    before     TEXT NOT NULL
);
"""

KINDS = ["business", "commuting", "personal"]
VEHICLE_KINDS = ["car", "van", "light truck", "heavy truck"]
SOURCES = {"odometer": "odometer", "gps": "GPS track", "route": "map route estimate"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def q(sql: str, args=(), one: bool = False):
    cur = get_db().execute(sql, args)
    return cur.fetchone() if one else cur.fetchall()


def run(sql: str, args=()) -> int:
    db = get_db()
    cur = db.execute(sql, args)
    db.commit()
    return cur.lastrowid


# ---------- orgs and users ----------

def create_org(name: str, is_demo: bool = False) -> int:
    return run("INSERT INTO orgs(name, is_demo, created_at) VALUES(?, ?, ?)", (name, int(is_demo), now()))


def org(org_id: int):
    return q("SELECT * FROM orgs WHERE id = ?", (org_id,), one=True)


def update_org(org_id: int, **fields) -> None:
    cols = ", ".join(f"{k} = ?" for k in fields)
    run(f"UPDATE orgs SET {cols} WHERE id = ?", (*fields.values(), org_id))


def create_user(org_id: int, email: str, password_hash: str, role: str = "owner") -> int:
    return run("INSERT INTO users(org_id, email, password_hash, role, created_at) VALUES(?,?,?,?,?)",
               (org_id, email.strip().lower(), password_hash, role, now()))


def user_by_email(email: str):
    return q("SELECT * FROM users WHERE email = ?", (email.strip().lower(),), one=True)


def set_password(user_id: int, password_hash: str) -> None:
    run("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))


def any_users() -> bool:
    return q("SELECT 1 FROM users LIMIT 1", one=True) is not None


def demo_org():
    return q("SELECT * FROM orgs WHERE is_demo = 1 ORDER BY id LIMIT 1", one=True)


# ---------- vehicles ----------

VEHICLE_COLS = ["name", "vin", "make", "model", "model_year", "body_class", "gvwr", "plate", "kind",
                "gross_weight_lbs", "agricultural", "placed_in_service", "personal_use_off_duty",
                "used_by_owner", "other_vehicle_personal", "active"]


def vehicles(org_id: int, include_inactive: bool = False):
    sql = "SELECT * FROM vehicles WHERE org_id = ?" + ("" if include_inactive else " AND active = 1")
    return q(sql + " ORDER BY name", (org_id,))


def vehicle(org_id: int, vehicle_id: int):
    return q("SELECT * FROM vehicles WHERE id = ? AND org_id = ?", (vehicle_id, org_id), one=True)


def vehicle_by_vin(org_id: int, vin: str):
    return q("SELECT * FROM vehicles WHERE org_id = ? AND vin = ?", (org_id, vin), one=True)


def save_vehicle(org_id: int, data: dict, vehicle_id: int | None = None) -> int:
    full = {c: data.get(c, "" if c in ("vin", "make", "model", "model_year", "body_class", "gvwr", "plate") else None)
            for c in VEHICLE_COLS}
    for c in ("agricultural", "personal_use_off_duty", "used_by_owner"):
        full[c] = full[c] or 0
    full["other_vehicle_personal"] = 1 if full["other_vehicle_personal"] is None else full["other_vehicle_personal"]
    full["active"] = 1 if full["active"] is None else full["active"]
    full["kind"] = full["kind"] or "van"
    vals = [full[c] for c in VEHICLE_COLS]
    if vehicle_id is None:
        return run(f"INSERT INTO vehicles(org_id, {', '.join(VEHICLE_COLS)}, created_at) "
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
    row = q("SELECT MAX(r) AS r FROM ("
            " SELECT MAX(end_odometer) AS r FROM trips WHERE vehicle_id = ? AND deleted_at IS NULL"
            " UNION ALL SELECT MAX(COALESCE(end_odometer, start_odometer)) FROM vehicle_years WHERE vehicle_id = ?)",
            (vehicle_id, vehicle_id), one=True)
    return row["r"]


# ---------- trips ----------

def trips(org_id: int, year: int | None = None, vehicle_id: int | None = None, status: str | None = "completed",
          limit: int | None = None):
    sql = ("SELECT t.*, v.name AS vehicle_name, v.plate AS vehicle_plate, v.vin AS vehicle_vin "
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
    return q("SELECT t.*, v.name AS vehicle_name FROM trips t JOIN vehicles v ON v.id = t.vehicle_id "
             "WHERE t.org_id = ? AND t.deleted_at IS NULL AND t.status IN ('planned', 'driving') "
             "ORDER BY t.trip_date, t.id", (org_id,))


def trip(org_id: int, trip_id: int):
    return q("SELECT t.*, v.name AS vehicle_name FROM trips t JOIN vehicles v ON v.id = t.vehicle_id "
             "WHERE t.id = ? AND t.org_id = ? AND t.deleted_at IS NULL", (trip_id, org_id), one=True)


def overlapping_trips(vehicle_id: int, start: int, end: int, exclude_id: int | None = None):
    return q("SELECT * FROM trips WHERE vehicle_id = ? AND deleted_at IS NULL AND id IS NOT ? "
             "AND start_odometer IS NOT NULL AND start_odometer < ? AND end_odometer > ?",
             (vehicle_id, exclude_id, end, start))


TRIP_COLS = ["vehicle_id", "trip_date", "kind", "status", "miles", "miles_source", "route_miles",
             "start_odometer", "end_odometer", "origin", "destination", "origin_lat", "origin_lng",
             "dest_lat", "dest_lng", "track", "purpose", "tolls_parking_cents", "completed_at"]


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
    return run(f"INSERT INTO trips(org_id, {', '.join(TRIP_COLS)}, driver, created_at, updated_at) "
               f"VALUES(?, {', '.join('?' * len(TRIP_COLS))}, ?, ?, ?)",
               (org_id, *[full[c] for c in TRIP_COLS], driver, ts, ts))


def _snapshot(trip_id: int, user: str, action: str) -> None:
    row = q("SELECT * FROM trips WHERE id = ?", (trip_id,), one=True)
    before = dict(row)
    before.pop("track", None)  # keep history rows small
    run("INSERT INTO trip_history(trip_id, changed_by, changed_at, action, before) VALUES(?,?,?,?,?)",
        (trip_id, user, now(), action, json.dumps(before)))


def update_trip(org_id: int, trip_id: int, fields: dict, user: str, record: bool = True) -> None:
    """record=False for status moves of a planned trip (not yet part of the tax log)."""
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
