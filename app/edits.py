"""Edit-version validation and expansion down to raw-track spans."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


class ServiceError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class RawSpan:
    """A contiguous frame range on a raw track, in track-frame coordinates."""

    track_id: str
    start: int  # inclusive
    end: int  # exclusive


def get_version(conn: sqlite3.Connection, version_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM edit_versions WHERE id = ?", (version_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(f"version {version_id} does not exist", 404)
    return row


def load_segments(conn: sqlite3.Connection, version_id: int) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM edit_segments WHERE version_id = ? ORDER BY position",
        (version_id,),
    ).fetchall()


def _slice_spans(spans: List[RawSpan], win_in: int, win_out: int) -> List[RawSpan]:
    """Slice an ordered, frame-contiguous span list to [win_in, win_out)."""
    out: List[RawSpan] = []
    cursor = 0
    for span in spans:
        length = span.end - span.start
        seg_start, seg_end = cursor, cursor + length
        if seg_end <= win_in:
            cursor = seg_end
            continue
        if seg_start >= win_out:
            break
        clip_start = max(seg_start, win_in)
        clip_end = min(seg_end, win_out)
        delta = clip_start - seg_start
        out.append(
            RawSpan(span.track_id, span.start + delta, span.start + (clip_end - seg_start))
        )
        cursor = seg_end
    return out


def expand_version(
    conn: sqlite3.Connection,
    version_id: int,
    require_finalized: bool = True,
) -> List[RawSpan]:
    """Expand a version to ordered raw-track spans.

    Iterative (no Python recursion limit), with explicit cycle detection.
    Referenced versions must exist and be finalized; referenced frame ranges
    must lie inside their length. Finalized content never changes, so repeated
    expansion is deterministic.

    ``require_finalized=False`` is used while finalizing the root version,
    which is still a draft at that moment; every referenced version must still
    be finalized.
    """
    root = get_version(conn, version_id)
    if require_finalized and root["status"] != "finalized":
        raise ServiceError(f"version {version_id} is not finalized", 409)

    @dataclass
    class Frame:
        vid: int
        segs: List[sqlite3.Row]
        idx: int
        anchor: int
        window: Optional[Tuple[int, int]]

    length_cache: Dict[int, int] = {version_id: root["length_frames"]}
    seg_cache: Dict[int, List[sqlite3.Row]] = {}

    def segs_of(vid: int) -> List[sqlite3.Row]:
        if vid not in seg_cache:
            v = get_version(conn, vid)
            if vid != version_id and v["status"] != "finalized":
                raise ServiceError(
                    f"referenced version {vid} is not finalized", 400
                )
            length_cache[vid] = v["length_frames"]
            seg_cache[vid] = load_segments(conn, vid)
        return seg_cache[vid]

    result: List[RawSpan] = []
    chain = {version_id}
    stack: List[Frame] = [Frame(version_id, segs_of(version_id), 0, 0, None)]

    while stack:
        frame = stack[-1]
        if frame.idx == len(frame.segs):
            stack.pop()
            chain.discard(frame.vid)
            if frame.window is not None:
                win_in, win_out = frame.window
                result[frame.anchor :] = _slice_spans(
                    result[frame.anchor :], win_in, win_out
                )
            continue

        seg = frame.segs[frame.idx]
        frame.idx += 1
        if seg["source_type"] == "raw":
            if not seg["track_id"]:
                raise ServiceError("raw segment requires track_id", 400)
            result.append(RawSpan(seg["track_id"], seg["src_in"], seg["src_out"]))
        else:
            ref_id = seg["source_version_id"]
            if ref_id is None:
                raise ServiceError("edit segment requires source_version_id", 400)
            if ref_id in chain:
                raise ServiceError(
                    f"recursive reference detected: version {frame.vid} -> {ref_id}",
                    400,
                )
            ref_segs = segs_of(ref_id)  # raises 404/409 if missing or draft
            ref_len = length_cache[ref_id]
            if seg["src_out"] > ref_len:
                raise ServiceError(
                    f"segment in version {frame.vid} references frames "
                    f"[{seg['src_in']}, {seg['src_out']}) of version {ref_id} "
                    f"but its length is {ref_len}",
                    400,
                )
            chain.add(ref_id)
            stack.append(
                Frame(ref_id, ref_segs, 0, len(result), (seg["src_in"], seg["src_out"]))
            )

    return result


def create_version(
    conn: sqlite3.Connection,
    name: str,
    segments: List[dict],
    now_iso: str,
) -> int:
    if not segments:
        raise ServiceError("a version needs at least one segment", 400)
    cur = conn.execute(
        "INSERT INTO edit_versions (name, status, length_frames, created_at) "
        "VALUES (?, 'draft', 0, ?)",
        (name, now_iso),
    )
    version_id = cur.lastrowid
    for position, seg in enumerate(segments):
        if seg["source_type"] == "raw":
            if not seg.get("track_id"):
                raise ServiceError("raw segment requires track_id", 400)
        else:
            ref_id = seg.get("source_version_id")
            if not ref_id:
                raise ServiceError(
                    "edit segment requires source_version_id", 400
                )
            # Existence is checked at creation; finality, bounds and
            # cycles are enforced at finalize time.
            get_version(conn, ref_id)
        conn.execute(
            "INSERT INTO edit_segments (version_id, position, source_type, track_id, "
            "source_version_id, src_in, src_out) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                version_id,
                position,
                seg["source_type"],
                seg.get("track_id"),
                seg.get("source_version_id"),
                seg["src_in"],
                seg["src_out"],
            ),
        )
    return version_id


def finalize_version(conn: sqlite3.Connection, version_id: int, now_iso: str) -> None:
    version = get_version(conn, version_id)
    if version["status"] == "finalized":
        raise ServiceError(f"version {version_id} is already finalized", 409)
    segments = load_segments(conn, version_id)
    if not segments:
        raise ServiceError("a version needs at least one segment", 400)

    # Full validation: existence, finality of references, bounds, cycles.
    spans = expand_version(conn, version_id, require_finalized=False)
    length = sum(s.end - s.start for s in spans)
    conn.execute(
        "UPDATE edit_versions SET status = 'finalized', length_frames = ?, "
        "finalized_at = ? WHERE id = ?",
        (length, now_iso, version_id),
    )
