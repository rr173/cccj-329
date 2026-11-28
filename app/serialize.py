"""Translation between DB rows / service objects and API models."""

from __future__ import annotations

import sqlite3
from typing import List, Optional

from .licenses import Gap
from .schemas import (
    GapOut,
    LicenseOut,
    ReleaseOut,
    ResolvedSpanOut,
    RecheckOut,
    SegmentOut,
    VersionOut,
)
from .timeutil import parse_iso


def license_out(row: sqlite3.Row) -> LicenseOut:
    return LicenseOut(
        id=row["id"],
        track_id=row["track_id"],
        frame_start=row["frame_start"],
        frame_end=row["frame_end"],
        region=row["region"],
        time_start=parse_iso(row["time_start"]),
        time_end=parse_iso(row["time_end"]),
        revoked_at=parse_iso(row["revoked_at"]) if row["revoked_at"] else None,
        revoked_commit_at=parse_iso(row["revoked_commit_at"])
        if row["revoked_commit_at"]
        else None,
        created_at=parse_iso(row["created_at"]),
    )


def segment_out(row: sqlite3.Row) -> SegmentOut:
    return SegmentOut(
        position=row["position"],
        source_type=row["source_type"],
        track_id=row["track_id"],
        source_version_id=row["source_version_id"],
        src_in=row["src_in"],
        src_out=row["src_out"],
    )


def version_out(conn: sqlite3.Connection, row: sqlite3.Row) -> VersionOut:
    segments = [
        segment_out(s)
        for s in conn.execute(
            "SELECT * FROM edit_segments WHERE version_id = ? ORDER BY position",
            (row["id"],),
        ).fetchall()
    ]
    return VersionOut(
        id=row["id"],
        name=row["name"],
        status=row["status"],
        length_frames=row["length_frames"],
        created_at=parse_iso(row["created_at"]),
        finalized_at=parse_iso(row["finalized_at"])
        if row["finalized_at"]
        else None,
        segments=segments,
    )


def gap_out(gap: Gap) -> GapOut:
    return GapOut(
        edit_frame_start=gap.edit_frame_start,
        edit_frame_end=gap.edit_frame_end,
        time_start=parse_iso(gap.time_start),
        time_end=parse_iso(gap.time_end),
        raw_locations=[
            ResolvedSpanOut(
                edit_frame_start=gap.edit_frame_start,
                edit_frame_end=gap.edit_frame_end,
                track_id=span.track_id,
                track_frame_start=span.start,
                track_frame_end=span.end,
            )
            for span in gap.raw
        ],
    )


def gaps_out(gaps: List[Gap]) -> List[GapOut]:
    return [gap_out(g) for g in gaps]


def release_out(row: sqlite3.Row, now_iso: Optional[str] = None) -> ReleaseOut:
    in_window = now_iso is None or (
        row["time_start"] <= now_iso < row["time_end"]
    )
    scheduled = row["scheduled_stop_at"]
    not_yet_stopped = scheduled is None or now_iso is None or now_iso < scheduled
    servable = row["status"] == "active" and in_window and not_yet_stopped
    return ReleaseOut(
        id=row["id"],
        version_id=row["version_id"],
        region=row["region"],
        time_start=parse_iso(row["time_start"]),
        time_end=parse_iso(row["time_end"]),
        status=row["status"],
        created_at=parse_iso(row["created_at"]),
        stopped_at=parse_iso(row["stopped_at"]) if row["stopped_at"] else None,
        scheduled_stop_at=parse_iso(scheduled) if scheduled else None,
        stop_note=row["stop_note"],
        servable=servable,
    )


def recheck_out(item: dict) -> RecheckOut:
    gaps = item.get("gaps") or []
    stopped_at: Optional = None
    note: Optional = None
    if item["action"] in ("stopped", "scheduled_stop"):
        first = min(g.time_start for g in gaps)
        stopped_at = parse_iso(first)
        note = (
            "coverage lost after revocation"
            if item["action"] == "stopped"
            else "coverage will be lost at the scheduled instant"
        )
    return RecheckOut(
        release_id=item["release_id"],
        action=item["action"],
        stopped_at=stopped_at,
        note=note,
        gaps=gaps_out(gaps),
    )
