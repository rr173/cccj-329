"""SQLite connection management and schema.

The driver is put into autocommit mode (``isolation_level=None``) so that the
application controls transactions explicitly. Every mutating service call runs
inside ``BEGIN IMMEDIATE`` ... ``COMMIT``: that acquires SQLite's reserved
write lock up front, so concurrent finalize/release/revocation requests are
serialized and each one re-evaluates rights against fully committed state.
WAL allows readers to keep working while a writer holds the lock.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DEFAULT_DB_PATH = os.environ.get(
    "DOC_DISTRIBUTION_DB", os.path.join(os.path.dirname(__file__), "..", "data.db")
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS licenses (
    id                 INTEGER PRIMARY KEY,
    track_id           TEXT    NOT NULL,
    frame_start        INTEGER NOT NULL,
    frame_end          INTEGER NOT NULL,   -- exclusive
    region             TEXT    NOT NULL,
    time_start         TEXT    NOT NULL,   -- ISO-8601 UTC, inclusive
    time_end           TEXT    NOT NULL,   -- ISO-8601 UTC, exclusive
    revoked_at         TEXT,               -- instant the revocation takes effect
    revoked_commit_at  TEXT,               -- instant the revocation was registered
    created_at         TEXT    NOT NULL,
    CHECK (frame_end > frame_start),
    CHECK (time_end > time_start),
    CHECK ((revoked_at IS NULL) = (revoked_commit_at IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_lic_region_track ON licenses(region, track_id);
CREATE INDEX IF NOT EXISTS idx_lic_revoked ON licenses(revoked_at);

CREATE TABLE IF NOT EXISTS edit_versions (
    id            INTEGER PRIMARY KEY,
    name          TEXT    NOT NULL,
    status        TEXT    NOT NULL CHECK (status IN ('draft', 'finalized')),
    length_frames INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL,
    finalized_at  TEXT
);

CREATE TABLE IF NOT EXISTS edit_segments (
    id                INTEGER PRIMARY KEY,
    version_id        INTEGER NOT NULL REFERENCES edit_versions(id) ON DELETE CASCADE,
    position          INTEGER NOT NULL,
    source_type       TEXT    NOT NULL CHECK (source_type IN ('raw', 'edit')),
    track_id          TEXT,
    source_version_id INTEGER REFERENCES edit_versions(id),
    src_in            INTEGER NOT NULL,
    src_out           INTEGER NOT NULL,  -- exclusive
    CHECK (src_out > src_in),
    CHECK (src_in >= 0),
    CHECK (source_type = 'edit' OR track_id IS NOT NULL),
    CHECK (source_type = 'raw' OR source_version_id IS NOT NULL),
    UNIQUE (version_id, position)
);
CREATE INDEX IF NOT EXISTS idx_seg_version ON edit_segments(version_id, position);
CREATE INDEX IF NOT EXISTS idx_seg_source ON edit_segments(source_version_id);

CREATE TABLE IF NOT EXISTS releases (
    id                INTEGER PRIMARY KEY,
    version_id        INTEGER NOT NULL REFERENCES edit_versions(id),
    region            TEXT    NOT NULL,
    time_start        TEXT    NOT NULL,  -- inclusive
    time_end          TEXT    NOT NULL,  -- exclusive
    status            TEXT    NOT NULL CHECK (status IN ('active', 'stopped')),
    created_at        TEXT    NOT NULL,
    stopped_at        TEXT,              -- effective instant supply was stopped
    scheduled_stop_at TEXT,              -- earliest known future uncovered instant
    stop_note         TEXT,
    CHECK (time_end > time_start),
    CHECK ((status = 'active') = (stopped_at IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_rel_status ON releases(status);
CREATE INDEX IF NOT EXISTS idx_rel_version ON releases(version_id);

CREATE TABLE IF NOT EXISTS release_stop_events (
    id         INTEGER PRIMARY KEY,
    release_id INTEGER NOT NULL REFERENCES releases(id),
    stopped_at TEXT    NOT NULL,
    note       TEXT    NOT NULL,
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stop_release ON release_stop_events(release_id);

CREATE TABLE IF NOT EXISTS quota_packs (
    id          INTEGER PRIMARY KEY,
    name        TEXT,
    total_slots INTEGER NOT NULL CHECK (total_slots > 0),
    time_start  TEXT    NOT NULL,   -- inclusive, the pack's availability window
    time_end    TEXT    NOT NULL,   -- exclusive
    created_at  TEXT    NOT NULL,
    CHECK (time_end > time_start)
);
CREATE INDEX IF NOT EXISTS idx_pack_window ON quota_packs(time_start, time_end);

CREATE TABLE IF NOT EXISTS quota_pack_regions (
    pack_id INTEGER NOT NULL REFERENCES quota_packs(id) ON DELETE CASCADE,
    region  TEXT    NOT NULL,
    PRIMARY KEY (pack_id, region)
);
CREATE INDEX IF NOT EXISTS idx_pack_region ON quota_pack_regions(region, pack_id);

CREATE TABLE IF NOT EXISTS bookings (
    id            INTEGER PRIMARY KEY,
    release_id    INTEGER NOT NULL REFERENCES releases(id),
    region        TEXT    NOT NULL,   -- release region, fixed at booking time
    time_start    TEXT    NOT NULL,   -- screening window, inclusive
    time_end      TEXT    NOT NULL,   -- exclusive
    status        TEXT    NOT NULL CHECK (status IN ('booked', 'checked_in', 'cancelled', 'expired')),
    status_reason TEXT,
    origin_pack_id INTEGER NOT NULL REFERENCES quota_packs(id),  -- preferred pack
    pack_id       INTEGER REFERENCES quota_packs(id),  -- set once, at check-in
    checked_in_at TEXT,
    cancelled_at  TEXT,
    expired_at    TEXT,
    created_at    TEXT    NOT NULL,
    CHECK (time_end > time_start),
    CHECK ((checked_in_at IS NULL) = (pack_id IS NULL)),
    CHECK ((status = 'checked_in') = (checked_in_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_booking_status ON bookings(status);
CREATE INDEX IF NOT EXISTS idx_booking_release ON bookings(release_id);
CREATE INDEX IF NOT EXISTS idx_booking_pack ON bookings(pack_id);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(
        db_path or DEFAULT_DB_PATH,
        timeout=10.0,
        isolation_level=None,  # explicit transaction control
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {10_000}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialize writers with an immediate write lock."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

@contextmanager
def request_db(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        init_db(conn)
        yield conn
    finally:
        conn.close()
