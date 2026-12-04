"""SQLite storage for vehicles, trips and yearly odometer readings.

Trips are never hard-deleted and every edit keeps the previous version in trip_history,
so the log can show it was kept as you went, not rewritten at tax time.
"""

import json
import sqlite3
from datetime import date, datetime, timezone

from flask import g

from auth import STATE_DIR

DB_PATH = STATE_DIR / "mileage.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vehicles (
    id                     INTEGER PRIMARY KEY,
    name                   TEXT NOT NULL,
    plate                  TEXT NOT NULL DEFAULT '',
    kind                   TEXT NOT NULL DEFAULT 'van',   -- car, van, light truck, heavy truck
    gross_weight_lbs       INTEGER,                       -- taxable gross weight, for Form 2290
    agricultural           INTEGER NOT NULL DEFAULT 0,
    placed_in_service      TEXT,                          -- YYYY-MM-DD, Schedule C line 43
    personal_use_off_duty  INTEGER NOT NULL DEFAULT 0,    -- Sch C 45 / 4562 line 34
    used_by_owner          INTEGER NOT NULL DEFAULT 0,    -- 4562 line 35
    other_vehicle_personal INTEGER NOT NULL DEFAULT 1,    -- Sch C 46 / 4562 line 36
    active                 INTEGER NOT NULL DEFAULT 1,
    created_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vehicle_years (
    vehicle_id      INTEGER NOT NULL REFERENCES vehicles(id),
    year            INTEGER NOT NULL,
    start_odometer  INTEGER,   -- reading on Jan 1 (or when placed in service)
    end_odometer    INTEGER,   -- reading on Dec 31 (or latest)
    PRIMARY KEY (vehicle_id, year)
);

CREATE TABLE IF NOT EXISTS trips (
    id              INTEGER PRIMARY KEY,
    vehicle_id      INTEGER NOT NULL REFERENCES vehicles(id),
    driver          TEXT NOT NULL,
    trip_date       TEXT NOT NULL,          -- YYYY-MM-DD
    kind            TEXT NOT NULL,          -- business, commuting, personal
    start_odometer  INTEGER NOT NULL,
    end_odometer    INTEGER NOT NULL,
    origin          TEXT NOT NULL,
    destination     TEXT NOT NULL,
    purpose         TEXT NOT NULL DEFAULT '',
    tolls_parking_cents INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,          -- when it was logged (shows it was timely)
    updated_at      TEXT NOT NULL,
    deleted_at      TEXT
);
CREATE INDEX IF NOT EXISTS trips_vehicle_date ON trips(vehicle_id, trip_date);

CREATE TABLE IF NOT EXISTS trip_history (
    id         INTEGER PRIMARY KEY,
    trip_id    INTEGER NOT NULL REFERENCES trips(id),
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    action     TEXT NOT NULL,              -- edit, delete
    before     TEXT NOT NULL               -- JSON of the row before the change
);
"""

KINDS = ["business", "commuting", "personal"]
VEHICLE_KINDS = ["car", "van", "light truck", "heavy truck"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(SCHEMA)


# ---------- settings ----------

def get_setting(key: str, default: str = "") -> str:
    row = get_db().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    db = get_db()
    db.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    db.commit()


# ---------- vehicles ----------

def vehicles(include_inactive: bool = False) -> list[sqlite3.Row]:
    sql = "SELECT * FROM vehicles" + ("" if include_inactive else " WHERE active = 1") + " ORDER BY name"
    return get_db().execute(sql).fetchall()


def vehicle(vehicle_id: int) -> sqlite3.Row | None:
    return get_db().execute("SELECT * FROM vehicles WHERE id = ?", (vehicle_id,)).fetchone()


def save_vehicle(data: dict, vehicle_id: int | None = None) -> int:
    db = get_db()
    cols = ["name", "plate", "kind", "gross_weight_lbs", "agricultural", "placed_in_service",
            "personal_use_off_duty", "used_by_owner", "other_vehicle_personal", "active"]
    vals = [data[c] for c in cols]
    if vehicle_id is None:
        cur = db.execute(f"INSERT INTO vehicles({', '.join(cols)}, created_at) "
                         f"VALUES({', '.join('?' * len(cols))}, ?)", (*vals, now()))
        vehicle_id = cur.lastrowid
    else:
        db.execute(f"UPDATE vehicles SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                   (*vals, vehicle_id))
    db.commit()
    return vehicle_id


def vehicle_year(vehicle_id: int, year: int) -> sqlite3.Row | None:
    return get_db().execute("SELECT * FROM vehicle_years WHERE vehicle_id = ? AND year = ?",
                            (vehicle_id, year)).fetchone()


def save_vehicle_year(vehicle_id: int, year: int, start: int | None, end: int | None) -> None:
    db = get_db()
    db.execute("INSERT INTO vehicle_years(vehicle_id, year, start_odometer, end_odometer) VALUES(?,?,?,?) "
               "ON CONFLICT(vehicle_id, year) DO UPDATE SET start_odometer = excluded.start_odometer, "
               "end_odometer = excluded.end_odometer", (vehicle_id, year, start, end))
    db.commit()


def last_odometer(vehicle_id: int) -> int | None:
    """Highest reading we know for a vehicle, to pre-fill the next trip's start."""
    row = get_db().execute(
        "SELECT MAX(r) AS r FROM ("
        " SELECT MAX(end_odometer) AS r FROM trips WHERE vehicle_id = ? AND deleted_at IS NULL"
        " UNION ALL SELECT MAX(COALESCE(end_odometer, start_odometer)) FROM vehicle_years WHERE vehicle_id = ?)",
        (vehicle_id, vehicle_id)).fetchone()
    return row["r"]


# ---------- trips ----------

def trips(year: int | None = None, vehicle_id: int | None = None, limit: int | None = None) -> list[sqlite3.Row]:
    sql = ("SELECT t.*, v.name AS vehicle_name, v.plate AS vehicle_plate, "
           "(t.end_odometer - t.start_odometer) AS miles "
           "FROM trips t JOIN vehicles v ON v.id = t.vehicle_id WHERE t.deleted_at IS NULL")
    args: list = []
    if year:
        sql += " AND t.trip_date BETWEEN ? AND ?"
        args += [f"{year}-01-01", f"{year}-12-31"]
    if vehicle_id:
        sql += " AND t.vehicle_id = ?"
        args.append(vehicle_id)
    sql += " ORDER BY t.trip_date DESC, t.start_odometer DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return get_db().execute(sql, args).fetchall()


def trip(trip_id: int) -> sqlite3.Row | None:
    return get_db().execute(
        "SELECT t.*, (t.end_odometer - t.start_odometer) AS miles FROM trips t "
        "WHERE t.id = ? AND t.deleted_at IS NULL", (trip_id,)).fetchone()


def overlapping_trips(vehicle_id: int, start: int, end: int, exclude_id: int | None = None) -> list[sqlite3.Row]:
    """Trips on the same vehicle whose odometer ranges overlap this one: usually a typo."""
    return get_db().execute(
        "SELECT * FROM trips WHERE vehicle_id = ? AND deleted_at IS NULL AND id IS NOT ? "
        "AND start_odometer < ? AND end_odometer > ?",
        (vehicle_id, exclude_id, end, start)).fetchall()


TRIP_COLS = ["vehicle_id", "trip_date", "kind", "start_odometer", "end_odometer",
             "origin", "destination", "purpose", "tolls_parking_cents"]


def add_trip(data: dict, driver: str) -> int:
    db = get_db()
    ts = now()
    cur = db.execute(
        f"INSERT INTO trips({', '.join(TRIP_COLS)}, driver, created_at, updated_at) "
        f"VALUES({', '.join('?' * len(TRIP_COLS))}, ?, ?, ?)",
        (*[data[c] for c in TRIP_COLS], driver, ts, ts))
    db.commit()
    return cur.lastrowid


def _snapshot(trip_id: int, user: str, action: str) -> None:
    row = get_db().execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
    get_db().execute("INSERT INTO trip_history(trip_id, changed_by, changed_at, action, before) VALUES(?,?,?,?,?)",
                     (trip_id, user, now(), action, json.dumps(dict(row))))


def update_trip(trip_id: int, data: dict, user: str) -> None:
    db = get_db()
    _snapshot(trip_id, user, "edit")
    db.execute(f"UPDATE trips SET {', '.join(c + ' = ?' for c in TRIP_COLS)}, updated_at = ? WHERE id = ?",
               (*[data[c] for c in TRIP_COLS], now(), trip_id))
    db.commit()


def delete_trip(trip_id: int, user: str) -> None:
    db = get_db()
    _snapshot(trip_id, user, "delete")
    db.execute("UPDATE trips SET deleted_at = ? WHERE id = ?", (now(), trip_id))
    db.commit()


def trip_history(trip_id: int) -> list[sqlite3.Row]:
    return get_db().execute("SELECT * FROM trip_history WHERE trip_id = ? ORDER BY changed_at",
                            (trip_id,)).fetchall()


def edited_trip_ids(year: int) -> set[int]:
    rows = get_db().execute(
        "SELECT DISTINCT h.trip_id FROM trip_history h JOIN trips t ON t.id = h.trip_id "
        "WHERE h.action = 'edit' AND t.trip_date BETWEEN ? AND ?", (f"{year}-01-01", f"{year}-12-31")).fetchall()
    return {r["trip_id"] for r in rows}


def parse_date(s: str) -> date:
    return date.fromisoformat(s)
