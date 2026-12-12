"""
database.py - SQLite persistence for the Flight Deal Tracking Agent.

Tables
------
config          key/value JSON store for every editable search parameter
search_runs     one row per search cycle (manual or scheduled)
price_history   every itinerary parsed during a run (+ whether it qualified)
alerts_sent     hashes of fares already e-mailed (prevents duplicate alerts)
worker_status   heartbeat / last run / next run / manual-run requests
drive_cache     cached OSRM road-drive times (home airport -> nearby airport)

The UI (app.py) and the background worker (worker.py) both open this file.
WAL journal mode lets them read/write concurrently without "database is locked".
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Any, Iterable

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("FLIGHTS_DB_PATH", os.path.join(BASE_DIR, "data", "flights.db"))


# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #
def _next_occurrence(month: int, day: int) -> date:
    """Next future date with the given month/day (e.g. the upcoming June 25)."""
    today = date.today()
    candidate = date(today.year, month, day)
    return candidate if candidate > today else date(today.year + 1, month, day)


def default_config() -> dict[str, Any]:
    outbound = _next_occurrence(6, 25)
    ret_start = date(outbound.year, 9, 1)
    ret_end = date(outbound.year, 9, 7)
    return {
        # --- origins ---------------------------------------------------------
        "home_airport": "YYZ",
        "selected_origins": ["YHM", "BUF", "IAG"],  # nearby hubs ticked in the suggester
        "custom_origins": [],                        # manually typed IATA codes
        "include_home_airport": True,
        "max_drive_hours": 4.5,                      # Tier 1 cut-off
        "tier2_max_km": 800,                         # Tier 2 straight-line cut-off
        "border_wait_hours": 0.5,                    # added when a drive crosses CA/US border
        # --- destinations ---------------------------------------------------
        "destinations": ["MAA", "BLR"],
        # --- trip ------------------------------------------------------------
        "trip_type": "round_trip",                   # round_trip | multi_city
        "open_jaw": True,                            # multi-city: may return from another destination
        "enforce_min_stops": True,
        "min_stops": 2,
        "outbound_date": outbound.isoformat(),
        "depart_after": "17:00",
        "depart_before": "23:59",
        "return_start": ret_start.isoformat(),
        "return_end": ret_end.isoformat(),
        "return_step_days": 1,
        "verify_return_leg": True,
        # --- constraints -----------------------------------------------------
        "max_layover_hours": 6.0,
        "max_price": 2000.0,
        "currency": "CAD",
        "seat": "economy",
        "adults": 1,
        # --- scraping / scheduling ------------------------------------------
        "fetch_mode": "auto",                        # auto (Playwright if installed) | playwright | http
        "request_delay_min": 4.0,
        "request_delay_max": 9.0,
        "max_retries": 3,
        "check_interval_hours": 6.0,
        "alerts_enabled": True,
    }


# --------------------------------------------------------------------------- #
# Connection helpers
# --------------------------------------------------------------------------- #
def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def get_conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    source          TEXT NOT NULL,          -- manual-ui | manual-worker | scheduled
    status          TEXT NOT NULL,          -- running | ok | error
    queries         INTEGER DEFAULT 0,
    flights_found   INTEGER DEFAULT 0,
    deals_found     INTEGER DEFAULT 0,
    alerts_sent     INTEGER DEFAULT 0,
    message         TEXT
);

CREATE TABLE IF NOT EXISTS price_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER REFERENCES search_runs(id),
    checked_at      TEXT NOT NULL,
    origin          TEXT NOT NULL,
    destination     TEXT NOT NULL,
    return_from     TEXT,
    trip_type       TEXT NOT NULL,
    depart_date     TEXT NOT NULL,
    return_date     TEXT,
    depart_time     TEXT,
    arrive_time     TEXT,
    airlines        TEXT,
    stops           INTEGER,
    layovers_json   TEXT,
    max_layover_min INTEGER,
    duration_min    INTEGER,
    price           REAL,
    currency        TEXT,
    url             TEXT,
    return_ok       INTEGER,                -- 1 yes, 0 no, NULL not checked
    return_json     TEXT,
    qualifies       INTEGER NOT NULL DEFAULT 0,
    reject_reason   TEXT,
    fare_hash       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ph_route ON price_history(origin, destination, checked_at);
CREATE INDEX IF NOT EXISTS ix_ph_run ON price_history(run_id);

CREATE TABLE IF NOT EXISTS alerts_sent (
    fare_hash   TEXT PRIMARY KEY,
    sent_at     TEXT NOT NULL,
    summary     TEXT
);

CREATE TABLE IF NOT EXISTS worker_status (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drive_cache (
    home        TEXT NOT NULL,
    iata        TEXT NOT NULL,
    hours       REAL NOT NULL,
    km          REAL NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (home, iata)
);
"""


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(SCHEMA)


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def get_config() -> dict[str, Any]:
    """Defaults overlaid with whatever the user saved."""
    init_db()
    cfg = default_config()
    with get_conn() as conn:
        for row in conn.execute("SELECT key, value FROM config"):
            try:
                cfg[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                pass
    return cfg


def save_config(updates: dict[str, Any]) -> None:
    init_db()
    now = _utcnow()
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO config(key, value, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            [(k, json.dumps(v), now) for k, v in updates.items()],
        )


def reset_config() -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM config")


# --------------------------------------------------------------------------- #
# Search runs & price history
# --------------------------------------------------------------------------- #
def start_run(source: str) -> int:
    init_db()
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO search_runs(started_at, source, status) VALUES(?,?,?)",
            (_utcnow(), source, "running"),
        )
        return int(cur.lastrowid)


def finish_run(run_id: int, status: str, queries: int = 0, flights_found: int = 0,
               deals_found: int = 0, alerts_sent: int = 0, message: str = "") -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE search_runs SET finished_at=?, status=?, queries=?, flights_found=?, "
            "deals_found=?, alerts_sent=?, message=? WHERE id=?",
            (_utcnow(), status, queries, flights_found, deals_found, alerts_sent, message[:2000], run_id),
        )


def record_itineraries(run_id: int, records: Iterable[dict[str, Any]]) -> int:
    rows = []
    now = _utcnow()
    for r in records:
        rows.append((
            run_id, now, r["origin"], r["destination"], r.get("return_from"), r["trip_type"],
            r["depart_date"], r.get("return_date"), r.get("depart_time"), r.get("arrive_time"),
            r.get("airlines"), r.get("stops"), json.dumps(r.get("layovers", [])),
            r.get("max_layover_min"), r.get("duration_min"), r.get("price"), r.get("currency"),
            r.get("url"), None if r.get("return_ok") is None else int(bool(r["return_ok"])),
            json.dumps(r.get("return_info")) if r.get("return_info") else None,
            int(bool(r.get("qualifies"))), r.get("reject_reason"), r["fare_hash"],
        ))
    if not rows:
        return 0
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO price_history(run_id, checked_at, origin, destination, return_from, trip_type, "
            "depart_date, return_date, depart_time, arrive_time, airlines, stops, layovers_json, "
            "max_layover_min, duration_min, price, currency, url, return_ok, return_json, qualifies, "
            "reject_reason, fare_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    return len(rows)


def get_runs(limit: int = 50) -> list[dict[str, Any]]:
    init_db()
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM search_runs ORDER BY id DESC LIMIT ?", (limit,))]


def get_latest_run_id(successful_only: bool = True) -> int | None:
    init_db()
    q = "SELECT id FROM search_runs WHERE status='ok' ORDER BY id DESC LIMIT 1" if successful_only \
        else "SELECT id FROM search_runs ORDER BY id DESC LIMIT 1"
    with get_conn() as conn:
        row = conn.execute(q).fetchone()
        return int(row["id"]) if row else None


def get_itineraries(run_id: int | None = None, qualifying_only: bool = False,
                    since_days: int | None = None, limit: int = 20000) -> list[dict[str, Any]]:
    init_db()
    where, params = [], []
    if run_id is not None:
        where.append("run_id = ?")
        params.append(run_id)
    if qualifying_only:
        where.append("qualifies = 1")
    if since_days is not None:
        where.append("checked_at >= datetime('now', ?)")
        params.append(f"-{int(since_days)} days")
    sql = "SELECT * FROM price_history"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY checked_at DESC, price ASC LIMIT ?"
    params.append(limit)
    with get_conn() as conn:
        out = []
        for r in conn.execute(sql, params):
            d = dict(r)
            d["layovers"] = json.loads(d.pop("layovers_json") or "[]")
            d["return_info"] = json.loads(d.pop("return_json")) if d.get("return_json") else None
            out.append(d)
        return out


def clear_history() -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM price_history")
        conn.execute("DELETE FROM search_runs")


# --------------------------------------------------------------------------- #
# Alert de-duplication
# --------------------------------------------------------------------------- #
def already_alerted(fare_hash: str) -> bool:
    init_db()
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM alerts_sent WHERE fare_hash=?", (fare_hash,)).fetchone() is not None


def mark_alerted(fare_hash: str, summary: str = "") -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO alerts_sent(fare_hash, sent_at, summary) VALUES(?,?,?)",
            (fare_hash, _utcnow(), summary[:500]),
        )


def count_alerts() -> int:
    init_db()
    with get_conn() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM alerts_sent").fetchone()[0])


def clear_alerts() -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM alerts_sent")


# --------------------------------------------------------------------------- #
# Worker status / manual run requests
# --------------------------------------------------------------------------- #
def set_status(key: str, value: Any) -> None:
    init_db()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO worker_status(key, value, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value), _utcnow()),
        )


def get_status() -> dict[str, Any]:
    init_db()
    with get_conn() as conn:
        out = {}
        for r in conn.execute("SELECT key, value, updated_at FROM worker_status"):
            try:
                out[r["key"]] = json.loads(r["value"]) if r["value"] is not None else None
            except json.JSONDecodeError:
                out[r["key"]] = r["value"]
            out[r["key"] + "__updated"] = r["updated_at"]
        return out


def request_worker_run() -> None:
    set_status("run_requested", True)


def pop_worker_run_request() -> bool:
    """Atomically read-and-clear the manual-run flag."""
    init_db()
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM worker_status WHERE key='run_requested'").fetchone()
        requested = bool(row and json.loads(row["value"] or "false"))
        if requested:
            conn.execute("UPDATE worker_status SET value='false', updated_at=? WHERE key='run_requested'",
                         (_utcnow(),))
        return requested


# --------------------------------------------------------------------------- #
# Drive-time cache (OSRM)
# --------------------------------------------------------------------------- #
def get_drive_cache(home: str, max_age_days: int = 90) -> dict[str, tuple[float, float]]:
    init_db()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT iata, hours, km FROM drive_cache WHERE home=? AND updated_at >= datetime('now', ?)",
            (home.upper(), f"-{max_age_days} days"),
        )
        return {r["iata"]: (r["hours"], r["km"]) for r in rows}


def save_drive_cache(home: str, values: dict[str, tuple[float, float]]) -> None:
    now = _utcnow()
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO drive_cache(home, iata, hours, km, updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(home, iata) DO UPDATE SET hours=excluded.hours, km=excluded.km, "
            "updated_at=excluded.updated_at",
            [(home.upper(), k, v[0], v[1], now) for k, v in values.items()],
        )


if __name__ == "__main__":
    init_db()
    print(f"Initialised {DB_PATH}")
    print(json.dumps(get_config(), indent=2))
