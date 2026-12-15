"""
Incidents and log warnings in SQLite (events.db in the data directory).

Every Event (state.add_alarm) is kept as a row, so incidents can be counted
and plotted over time (Incidents card on the dashboard). Log lines
of level WARNING and above are kept too, so they survive a restart.

Rows are queued in memory and written together every FLUSH_SECONDS, so a
burst of warnings costs one write, not one per line.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path

from app.config import resolve_data_path

logger = logging.getLogger(__name__)

FLUSH_SECONDS = 10
KEEP_EVENT_DAYS = 400      # events that do not count as incidents; incidents are kept for good
KEEP_LOG_LINES = 20000
MAX_QUEUE = 20000          # rows waiting for the next write; the oldest go if it overflows

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,          -- unix time
    level     TEXT NOT NULL,          -- error | warning | info
    kind      TEXT NOT NULL,          -- alarm, stale, opcua, influx, sqlite, smtp, ...
    subject   TEXT NOT NULL,          -- rule or connection the event is about
    message   TEXT NOT NULL,
    incident  INTEGER NOT NULL        -- 1 = counts in the statistics
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    levelno   INTEGER NOT NULL,
    text      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS log_ts ON log(ts);
"""

_events: deque = deque(maxlen=MAX_QUEUE)
_logs: deque = deque(maxlen=MAX_QUEUE)
_db_lock = threading.Lock()
_last_prune = 0.0


def db_path() -> Path:
    return Path(resolve_data_path("events.db"))


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript(_SCHEMA)
    return db


def add_event(level: str, source: str, subject: str, message: str, incident: bool | None = None,
              ts: float | None = None) -> None:
    if incident is None:
        incident = level in ("warning", "error")
    kind = source.split(":", 1)[0]
    _events.append((ts or time.time(), level, kind, subject or source, message, int(incident)))


def add_log(ts: float, levelno: int, text: str) -> None:
    _logs.append((ts, levelno, text))


def flush() -> None:
    """Write the queued rows (blocking: call it in a thread)."""
    global _last_prune
    ev = [_events.popleft() for _ in range(len(_events))]
    lg = [_logs.popleft() for _ in range(len(_logs))]
    now = time.time()
    prune = now - _last_prune > 3600
    if not ev and not lg and not prune:
        return
    with _db_lock:
        db = _connect()
        try:
            if ev:
                db.executemany("INSERT INTO events (ts, level, kind, subject, message, incident) "
                               "VALUES (?, ?, ?, ?, ?, ?)", ev)
            if lg:
                db.executemany("INSERT INTO log (ts, levelno, text) VALUES (?, ?, ?)", lg)
            if prune:
                _last_prune = now
                db.execute("DELETE FROM events WHERE incident = 0 AND ts < ?", (now - KEEP_EVENT_DAYS * 86400,))
                db.execute("DELETE FROM log WHERE id <= (SELECT MAX(id) FROM log) - ?", (KEEP_LOG_LINES,))
            db.commit()
        except Exception:
            # Not written (disk full, locked): keep the rows for the next flush
            _events.extendleft(reversed(ev))
            _logs.extendleft(reversed(lg))
            raise
        finally:
            db.close()


async def run() -> None:
    """Background task: write every FLUSH_SECONDS, and once more when stopped."""
    try:
        while True:
            await asyncio.sleep(FLUSH_SECONDS)
            try:
                await asyncio.to_thread(flush)
            except Exception as exc:
                logger.error("Storing events failed: %s", exc)
    except asyncio.CancelledError:
        try:
            flush()
        except Exception:
            pass
        raise


MAX_POINTS = 50000       # newest incidents sent to the chart at most


def points(since: float, subjects: list[str] | None = None,
           limit: int = MAX_POINTS) -> list[tuple[float, str, str]]:
    """(unix time, subject, kind) of every incident since a time, newest
    first; only those of the given subjects if any are given."""
    sql = "SELECT ts, subject, kind FROM events WHERE incident = 1 AND ts >= ?"
    args: list = [since]
    if subjects:
        sql += f" AND subject IN ({','.join('?' * len(subjects))})"
        args.extend(subjects)
    with _db_lock:
        db = _connect()
        try:
            return db.execute(sql + " ORDER BY ts DESC, id DESC LIMIT ?", (*args, limit)).fetchall()
        finally:
            db.close()


def subjects() -> list[tuple[str, str, int]]:
    """(subject, kind, number of incidents) over everything kept, most first."""
    with _db_lock:
        db = _connect()
        try:
            return db.execute("SELECT subject, MIN(kind), COUNT(*) AS n FROM events WHERE incident = 1 "
                              "GROUP BY subject ORDER BY n DESC, subject").fetchall()
        finally:
            db.close()


def logs(min_level: int, limit: int = 1000) -> list[tuple[float, int, str]]:
    """Stored log lines at or above a level, newest first."""
    with _db_lock:
        db = _connect()
        try:
            return db.execute("SELECT ts, levelno, text FROM log WHERE levelno >= ? "
                              "ORDER BY id DESC LIMIT ?", (min_level, limit)).fetchall()
        finally:
            db.close()
