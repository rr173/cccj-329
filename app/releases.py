"""Releases: acceptance, re-check after revocation, and stopping supply."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import List, Optional

from .edits import ServiceError, expand_version, get_version
from .licenses import Gap, evaluate_coverage
from .timeutil import ensure_utc, now_utc, parse_iso, to_iso


@dataclass
class ReleaseResult:
    release_id: int
    gaps: List[Gap]


def create_release(conn: sqlite3.Connection, data: dict, now_iso: str) -> ReleaseResult:
    """Register a release only if the whole window is covered.

    The coverage rectangle already clips revoked licenses at their revocation
    instant, so "fully covered" means fully covered for the entire requested
    broadcast window at commit time. Runs inside the caller's
    BEGIN IMMEDIATE transaction against committed state only.
    """
    version = get_version(conn, data["version_id"])
    if version["status"] != "finalized":
        raise ServiceError(
            f"version {data['version_id']} is not finalized", 409
        )
    ts = to_iso(ensure_utc(data["time_start"]))
    te = to_iso(ensure_utc(data["time_end"]))
    if te <= ts:
        raise ServiceError("time_end must be greater than time_start", 400)

    spans = expand_version(conn, data["version_id"])
    gaps = evaluate_coverage(conn, spans, data["region"], ts, te)
    if gaps:
        raise ServiceError("coverage incomplete: release refused", 422)

    cur = conn.execute(
        "INSERT INTO releases (version_id, region, time_start, time_end, "
        "status, created_at) VALUES (?, ?, ?, ?, 'active', ?)",
        (data["version_id"], data["region"], ts, te, now_iso),
    )
    return ReleaseResult(cur.lastrowid, gaps)


def _stop_release(
    conn: sqlite3.Connection, release: sqlite3.Row, stopped_at: str, note: str, now_iso: str
) -> None:
    conn.execute(
        "UPDATE releases SET status = 'stopped', stopped_at = ?, "
        "scheduled_stop_at = NULL, stop_note = ? WHERE id = ?",
        (stopped_at, note, release["id"]),
    )
    conn.execute(
        "INSERT INTO release_stop_events (release_id, stopped_at, note, created_at) "
        "VALUES (?, ?, ?, ?)",
        (release["id"], stopped_at, note, now_iso),
    )


def _schedule_stop(conn: sqlite3.Connection, release: sqlite3.Row, when: str) -> None:
    """Remember a future uncovered instant without stopping supply early."""
    conn.execute(
        "UPDATE releases SET scheduled_stop_at = ? WHERE id = ?",
        (when, release["id"]),
    )


def recheck_release(
    conn: sqlite3.Connection,
    release: sqlite3.Row,
    now: Optional[object] = None,
) -> List[Gap]:
    """Re-evaluate one not-yet-ended release against current licenses.

    Stopped releases are never auto-revived. For an active release the whole
    requested window is re-evaluated (revoked licenses are clipped at their
    revocation instant):

    * a gap whose earliest uncovered instant is in the past or now -> stop
      supply from that earliest instant, preserving earlier legal history;
    * a gap that only starts in the future -> remember it as a scheduled stop,
      keep serving until then;
    * no gap -> fully covered, clear any previously scheduled stop.
    """
    now_dt = ensure_utc(now or now_utc())
    now_iso = to_iso(now_dt)
    if release["status"] == "stopped":
        return []
    if release["time_end"] <= now_iso:
        return []

    spans = expand_version(conn, release["version_id"])
    gaps = evaluate_coverage(
        conn,
        spans,
        release["region"],
        release["time_start"],
        release["time_end"],
    )
    if not gaps:
        if release["scheduled_stop_at"] is not None:
            _schedule_stop(conn, release, None)
        return []

    earliest = min(g.time_start for g in gaps)
    if earliest <= now_iso:
        note = (
            "coverage lost after revocation; earliest uncovered instant "
            f"{earliest}"
        )
        _stop_release(conn, release, earliest, note, now_iso)
    else:
        _schedule_stop(conn, release, earliest)
    return gaps


def recheck_after_revocation(
    conn: sqlite3.Connection, effective_at: str, now_iso: str
) -> List[dict]:
    """Re-check every active, not-yet-ended release after a revocation."""
    rows = conn.execute(
        "SELECT * FROM releases WHERE status = 'active' AND time_end > ?",
        (now_iso,),
    ).fetchall()
    results: List[dict] = []
    for release in rows:
        gaps = recheck_release(conn, release, now=parse_iso(now_iso))
        if not gaps:
            action = "kept"
        elif min(g.time_start for g in gaps) <= now_iso:
            action = "stopped"
        else:
            action = "scheduled_stop"
        results.append(
            {
                "release_id": release["id"],
                "action": action,
                "gaps": gaps,
            }
        )
    return results


def refresh_release(conn: sqlite3.Connection, release: sqlite3.Row) -> sqlite3.Row:
    """Lazy read-time re-check so stopped versions are never served as active."""
    if release["status"] == "active":
        recheck_release(conn, release)
        release = conn.execute(
            "SELECT * FROM releases WHERE id = ?", (release["id"],)
        ).fetchone()
    return release


def refresh_all_active(conn: sqlite3.Connection, now=None) -> None:
    """Lazily re-check every active, not-yet-ended release in one transaction."""
    now_dt = ensure_utc(now or now_utc())
    now_iso = to_iso(now_dt)
    rows = conn.execute(
        "SELECT * FROM releases WHERE status = 'active' AND time_end > ?",
        (now_iso,),
    ).fetchall()
    for row in rows:
        recheck_release(conn, row, now=now_dt)


def is_servable(release: sqlite3.Row, now_iso: str) -> bool:
    if release["status"] != "active":
        return False
    if not (release["time_start"] <= now_iso < release["time_end"]):
        return False
    scheduled = release["scheduled_stop_at"]
    if scheduled is not None and scheduled <= now_iso:
        return False
    return True
