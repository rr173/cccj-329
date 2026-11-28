"""Licenses and two-dimensional (time window x frame range) coverage."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from . import intervals
from .edits import RawSpan
from .timeutil import ensure_utc, parse_iso, to_iso


def _instant(value) -> str:
    """Normalize datetime or ISO-8601 string to a UTC ISO string."""
    if isinstance(value, str):
        return to_iso(parse_iso(value))
    return to_iso(ensure_utc(value))


@dataclass(frozen=True)
class Gap:
    """One uncovered piece, located both on the final cut and on raw material."""

    edit_frame_start: int
    edit_frame_end: int
    time_start: str
    time_end: str
    raw: List[RawSpan]


def add_license(conn: sqlite3.Connection, data: dict, now_iso: str) -> int:
    cur = conn.execute(
        "INSERT INTO licenses (track_id, frame_start, frame_end, region, "
        "time_start, time_end, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            data["track_id"],
            data["frame_start"],
            data["frame_end"],
            data["region"],
            to_iso(ensure_utc(data["time_start"])),
            to_iso(ensure_utc(data["time_end"])),
            now_iso,
        ),
    )
    return cur.lastrowid


def _region_licenses(
    conn: sqlite3.Connection,
    region: str,
    ts: str,
    te: str,
) -> List[sqlite3.Row]:
    """All licenses of a region whose frame/time rectangles may matter.

    Revoked licenses are included: their effective time rectangle is clipped
    to their revocation instant by :func:`evaluate_coverage`.
    """
    return conn.execute(
        "SELECT * FROM licenses WHERE region = ? "
        "AND time_start < ? AND time_end > ? ORDER BY id",
        (region, te, ts),
    ).fetchall()


def _license_time_window(lic: sqlite3.Row, ts: str, te: str) -> Optional[Tuple[str, str]]:
    """The effective half-open time rectangle of a license, in window coords.

    A revoked license only contributes up to (not including) its revocation
    instant. Returns None when nothing is left inside the requested window.
    """
    start = max(lic["time_start"], ts)
    end = min(lic["time_end"], te)
    if lic["revoked_at"] is not None:
        end = min(end, lic["revoked_at"])
    if end <= start:
        return None
    return start, end


def evaluate_coverage(
    conn: sqlite3.Connection,
    spans: Sequence[RawSpan],
    region: str,
    time_start,
    time_end,
) -> List[Gap]:
    """Return all uncovered (frame, time) pieces of the request.

    The request is the rectangle ``[0, cut_length) x [time_start, time_end)``
    over the cut's raw spans. Each license is a rectangle
    ``frame range x time range`` on one track; a revoked license's rectangle
    is clipped at its revocation instant. The algorithm:

    1. split every span at every intersecting license's frame boundaries into
       atomic frame cells;
    2. for each cell, union the effective time windows of the licenses
       covering it and subtract that union from the requested window;
    3. coalesce adjacent cells sharing the same uncovered time window.

    Adjacent/overlapping licenses therefore combine, while a frame range and a
    time range covered by *different* licenses still show as a gap unless some
    license set actually covers the concrete (frame, time) point. Because the
    same clipping rule is applied everywhere, the function serves both release
    acceptance (window must be fully covered now and until it ends) and
    post-revocation re-checks (future revocations surface as future gaps).
    """
    ts = _instant(time_start)
    te = _instant(time_end)
    licenses = _region_licenses(conn, region, ts, te)

    gaps: List[Gap] = []
    edit_offset = 0
    for span in spans:
        span_len = span.end - span.start
        intersecting = []
        for lic in licenses:
            if (
                lic["track_id"] == span.track_id
                and lic["frame_end"] > span.start
                and lic["frame_start"] < span.end
                and _license_time_window(lic, ts, te) is not None
            ):
                intersecting.append(lic)
        # Frame boundaries partition the span into atomic cells.
        bounds = {span.start, span.end}
        for lic in intersecting:
            bounds.add(max(span.start, lic["frame_start"]))
            bounds.add(min(span.end, lic["frame_end"]))
        ordered = sorted(bounds)

        for cell_start, cell_end in zip(ordered, ordered[1:]):
            covered_times: List[Tuple[str, str]] = []
            for lic in intersecting:
                if lic["frame_start"] <= cell_start and lic["frame_end"] >= cell_end:
                    window = _license_time_window(lic, ts, te)
                    if window is not None:
                        covered_times.append(window)
            merged = intervals.merge_times(covered_times)
            for g_start, g_end in intervals.subtract((ts, te), merged):
                rel_start = cell_start - span.start
                rel_end = cell_end - span.start
                gaps.append(
                    Gap(
                        edit_frame_start=edit_offset + rel_start,
                        edit_frame_end=edit_offset + rel_end,
                        time_start=g_start,
                        time_end=g_end,
                        raw=[
                            RawSpan(span.track_id, cell_start, cell_end),
                        ],
                    )
                )
        edit_offset += span_len

    return _merge_gaps(gaps)


def _merge_gaps(gaps: List[Gap]) -> List[Gap]:
    """Coalesce adjacent cut-frame gaps sharing a time window and a raw track."""
    if not gaps:
        return []
    gaps = sorted(gaps, key=lambda g: (g.time_start, g.time_end, g.edit_frame_start))
    merged: List[Gap] = []
    for gap in gaps:
        if merged:
            prev = merged[-1]
            same_window = (
                gap.time_start == prev.time_start and gap.time_end == prev.time_end
            )
            adjacent = gap.edit_frame_start == prev.edit_frame_end
            same_span = (
                len(prev.raw) == 1
                and len(gap.raw) == 1
                and prev.raw[0].track_id == gap.raw[0].track_id
                and prev.raw[0].end == gap.raw[0].start
            )
            if same_window and adjacent and same_span:
                merged[-1] = Gap(
                    edit_frame_start=prev.edit_frame_start,
                    edit_frame_end=gap.edit_frame_end,
                    time_start=prev.time_start,
                    time_end=prev.time_end,
                    raw=[RawSpan(prev.raw[0].track_id, prev.raw[0].start, gap.raw[0].end)],
                )
                continue
        merged.append(gap)
    return merged


def revoke_license(
    conn: sqlite3.Connection,
    license_id: int,
    effective_at,
    commit_at,
) -> str:
    """Mark a license revoked and return the effective instant (ISO UTC).

    Revoking one license never touches another license row; releases that lose
    coverage are re-checked separately by the caller.
    """
    row = conn.execute(
        "SELECT * FROM licenses WHERE id = ?", (license_id,)
    ).fetchone()
    if row is None:
        from .edits import ServiceError

        raise ServiceError(f"license {license_id} does not exist", 404)
    if row["revoked_at"] is not None:
        from .edits import ServiceError

        raise ServiceError(f"license {license_id} is already revoked", 409)
    commit_iso = to_iso(ensure_utc(commit_at))
    if effective_at is None:
        eff_iso = commit_iso
    else:
        eff_iso = to_iso(ensure_utc(effective_at))
        if eff_iso < commit_iso:
            from .edits import ServiceError

            raise ServiceError(
                "effective_at cannot be earlier than the registration instant",
                422,
            )
    conn.execute(
        "UPDATE licenses SET revoked_at = ?, revoked_commit_at = ? WHERE id = ?",
        (eff_iso, commit_iso, license_id),
    )
    return eff_iso
