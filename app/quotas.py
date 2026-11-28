"""Quota packs (screening slots), bookings, and check-in ("核销").

A quota pack grants ``total_slots`` screenings, restricted to one or more
regions and to an availability window. A booking is a single future screening
of an existing release; it must be fully covered by the release's rights for
the whole booked window and must lie entirely inside a quota pack that applies
to the release's region.

Capacity model
--------------
A pack's ``total_slots`` is a cumulative count of screenings: each verified
(checked-in) screening consumes exactly one slot, whatever its window.

* A *checked-in* booking permanently consumes one slot of the pack recorded at
  check-in. That fact is immutable: cancellation, revocation, expiry and later
  re-balancing never rewrite ``pack_id`` / ``checked_in_at``; an already
  checked-in screening can never be cancelled.
* Pending (``booked``) reservations are claims on slots. Each pack has
  ``total_slots - checked_in_count`` free slots, and a reservation is eligible
  for a pack when the pack lists the release's region and its availability
  window fully contains the booked window. Acceptance runs a bipartite
  matching (augmenting paths) over all pending reservations plus the
  candidate, so a booking is accepted exactly when every existing valid
  reservation *and* the new screening can all be honoured at once.
* Because reservations are matched — not pinned — to a pack, a booking is
  never refused merely because an earlier reservation picked the same pack:
  the matching moves unstarted reservations between applicable packs freely
  before deciding that capacity is exhausted.
* Check-in re-matches the pending reservations, consumes the slot from the
  pack the booking is matched to, and records that pack immutably.

Invariant maintained by every operation: the pending reservations plus the
slots already checked in never exceed any pack's ``total_slots``. Expiry and
cancellation only remove reservations; check-in converts a pending
reservation into the very slot it was matched to. Hence no interleaving of
book / cancel / revoke / check-in can overspend a pack.

``bookings.origin_pack_id`` remembers the pack selected at booking time. It is
only a preference for check-in; the authoritative source is ``pack_id``.
"""

from __future__ import annotations

import sqlite3
from typing import Dict, List, Optional, Set, Tuple

from .edits import ServiceError, expand_version
from .licenses import evaluate_coverage
from .releases import refresh_release
from .timeutil import ensure_utc, to_iso

BOOKED = "booked"
CHECKED_IN = "checked_in"
CANCELLED = "cancelled"
EXPIRED = "expired"

Window = Tuple[str, str]


# ----------------------------------------------------------------- packs ----


def add_quota_pack(conn: sqlite3.Connection, data: dict, now_iso: str) -> int:
    ts = to_iso(ensure_utc(data["time_start"]))
    te = to_iso(ensure_utc(data["time_end"]))
    if te <= ts:
        raise ServiceError("time_end must be greater than time_start", 400)
    regions = sorted({r.strip() for r in data["regions"] if r.strip()})
    if not regions:
        raise ServiceError("a quota pack needs at least one region", 400)
    cur = conn.execute(
        "INSERT INTO quota_packs (name, total_slots, time_start, time_end, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (data.get("name"), data["total_slots"], ts, te, now_iso),
    )
    pack_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO quota_pack_regions (pack_id, region) VALUES (?, ?)",
        [(pack_id, region) for region in regions],
    )
    return pack_id


def get_pack(conn: sqlite3.Connection, pack_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM quota_packs WHERE id = ?", (pack_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(f"quota pack {pack_id} does not exist", 404)
    return row


def pack_regions(conn: sqlite3.Connection, pack_id: int) -> List[str]:
    rows = conn.execute(
        "SELECT region FROM quota_pack_regions WHERE pack_id = ? ORDER BY region",
        (pack_id,),
    ).fetchall()
    return [r["region"] for r in rows]


def pack_checked_in_count(conn: sqlite3.Connection, pack_id: int) -> int:
    """Slots permanently consumed by verified screenings."""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM bookings WHERE pack_id = ? AND status = ?",
        (pack_id, CHECKED_IN),
    ).fetchone()
    return row["c"]


def pack_pending_count(conn: sqlite3.Connection, pack_id: int) -> int:
    """Unstarted reservations currently planned against this pack.

    Reservations are matched to packs (and may be re-balanced), so this is the
    count the live matching assigns to the pack — not merely the pack each
    booking preferred when it was created.
    """
    return pending_counts(conn).get(pack_id, 0)


def pending_counts(conn: sqlite3.Connection) -> Dict[int, int]:
    """Per-pack counts of pending reservations under the live matching."""
    matched = _match_reservations(conn)
    counts: Dict[int, int] = {}
    if matched is None:
        # Should be impossible under the maintained invariant; fall back to the
        # preferred pack so reads stay informative rather than erroring.
        for row in conn.execute(
            "SELECT origin_pack_id AS pid, COUNT(*) AS c FROM bookings "
            "WHERE status = ? GROUP BY origin_pack_id",
            (BOOKED,),
        ):
            counts[row["pid"]] = row["c"]
        return counts
    for pack_id in matched.values():
        counts[pack_id] = counts.get(pack_id, 0) + 1
    return counts


def pack_free_slots(conn: sqlite3.Connection, pack: sqlite3.Row) -> int:
    """Slots not yet consumed by verified screenings (the hard budget)."""
    return max(0, pack["total_slots"] - pack_checked_in_count(conn, pack["id"]))


# ------------------------------------------------------- pack eligibility ---


def _applicable_packs(
    conn: sqlite3.Connection, region: str, window: Window
) -> List[sqlite3.Row]:
    """Packs of the region whose availability window fully contains ``window``."""
    return conn.execute(
        "SELECT p.* FROM quota_packs p "
        "JOIN quota_pack_regions r ON r.pack_id = p.id "
        "WHERE r.region = ? AND p.time_start <= ? AND p.time_end >= ? "
        "ORDER BY p.id",
        (region, window[0], window[1]),
    ).fetchall()


# --------------------------------------------------- reservation placement --


class _Demand:
    """One unstarted reservation to place on a pack."""

    __slots__ = ("booking_id", "region", "window")

    def __init__(self, booking_id: Optional[int], region: str, window: Window):
        self.booking_id = booking_id
        self.region = region
        self.window = window


def _match_reservations(
    conn: sqlite3.Connection,
    extra: Optional[_Demand] = None,
    prefer: Optional[Dict[int, int]] = None,
) -> Optional[Dict[Optional[int], int]]:
    """Match every pending reservation (plus ``extra``) to one eligible slot.

    Classic augmenting-path (Kuhn) bipartite matching where each pack
    contributes ``total_slots - checked_in_count`` identical slots. Returns a
    booking-id -> pack-id mapping, or ``None`` when no assignment exists.
    ``prefer`` maps booking ids to the pack tried first (the pack recorded when
    the reservation was created).
    """
    demands: List[_Demand] = []
    for row in conn.execute(
        "SELECT id, region, time_start, time_end FROM bookings "
        "WHERE status = ? ORDER BY id",
        (BOOKED,),
    ):
        demands.append(
            _Demand(row["id"], row["region"], (row["time_start"], row["time_end"]))
        )
    if extra is not None:
        demands.append(extra)

    free: Dict[int, int] = {}
    eligibility: Dict[Optional[int], List[int]] = {}
    for demand in demands:
        order = []
        for pack in _applicable_packs(conn, demand.region, demand.window):
            if pack["id"] not in free:
                free[pack["id"]] = pack_free_slots(conn, pack)
            order.append(pack["id"])
        preferred = prefer.get(demand.booking_id) if prefer else None
        if preferred in order:
            order.remove(preferred)
            order.insert(0, preferred)
        eligibility[demand.booking_id] = order

    assigned: Dict[Optional[int], int] = {}

    def augment(booking_id: Optional[int], visited: Set[int]) -> bool:
        for pack_id in eligibility[booking_id]:
            if pack_id in visited:
                continue
            visited.add(pack_id)
            holders = [bid for bid, pid in assigned.items() if pid == pack_id]
            if len(holders) < free[pack_id]:
                assigned[booking_id] = pack_id
                return True
            for other_id in holders:
                del assigned[other_id]
                if augment(other_id, visited):
                    assigned[booking_id] = pack_id
                    return True
                assigned[other_id] = pack_id
        return False

    for demand in demands:
        if not augment(demand.booking_id, set()):
            return None
    return assigned


# -------------------------------------------------------------- bookings ----


def get_booking(conn: sqlite3.Connection, booking_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM bookings WHERE id = ?", (booking_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(f"booking {booking_id} does not exist", 404)
    return row


def create_booking(conn: sqlite3.Connection, data: dict, now) -> int:
    now_iso = to_iso(ensure_utc(now))
    # Drop any reservation that already lapsed, so only *valid* existing
    # bookings participate in the capacity decision.
    expire_stale_bookings(conn, now)
    release = conn.execute(
        "SELECT * FROM releases WHERE id = ?", (data["release_id"],)
    ).fetchone()
    if release is None:
        raise ServiceError(f"release {data['release_id']} does not exist", 404)
    release = refresh_release(conn, release)
    if release["status"] != "active":
        raise ServiceError(
            f"release {release['id']} is {release['status']} and cannot be booked",
            409,
        )

    start = to_iso(ensure_utc(data["time_start"]))
    end = to_iso(ensure_utc(data["time_end"]))
    if end <= start:
        raise ServiceError("time_end must be greater than time_start", 400)
    if start < now_iso:
        raise ServiceError("booking window must be in the future", 422)
    if not (release["time_start"] <= start and end <= release["time_end"]):
        raise ServiceError(
            "booking window must lie inside the release's supply window", 422
        )

    # The release itself must be able to supply the whole booked window.
    spans = expand_version(conn, release["version_id"])
    gaps = evaluate_coverage(conn, spans, release["region"], start, end)
    if gaps:
        raise ServiceError(
            "release cannot supply the whole booking window: booking refused", 422
        )

    # The window must fit inside at least one applicable quota pack.
    if not _applicable_packs(conn, release["region"], (start, end)):
        raise ServiceError(
            "booking window is not fully inside any applicable quota pack", 422
        )

    # All pending reservations and the new screening must be placeable at once.
    demand = _Demand(None, release["region"], (start, end))
    matched = _match_reservations(conn, extra=demand)
    if matched is None:
        raise ServiceError(
            "quota exhausted: not enough free slots for this screening", 409
        )

    cur = conn.execute(
        "INSERT INTO bookings (release_id, region, time_start, time_end, status, "
        "origin_pack_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            release["id"],
            release["region"],
            start,
            end,
            BOOKED,
            matched[None],
            now_iso,
        ),
    )
    return cur.lastrowid


def cancel_booking(conn: sqlite3.Connection, booking_id: int, now) -> sqlite3.Row:
    now_iso = to_iso(ensure_utc(now))
    booking = get_booking(conn, booking_id)
    if booking["status"] != BOOKED:
        raise ServiceError(
            f"booking {booking_id} is {booking['status']} and cannot be cancelled",
            409,
        )
    conn.execute(
        "UPDATE bookings SET status = ?, status_reason = ?, cancelled_at = ? "
        "WHERE id = ?",
        (CANCELLED, "cancelled before check-in", now_iso, booking_id),
    )
    return get_booking(conn, booking_id)


def _rights_lost_at(
    conn: sqlite3.Connection, booking: sqlite3.Row
) -> Optional[str]:
    """Earliest instant from which the release can no longer serve the window.

    A screening needs the release to supply the *entire* booked window. Revoked
    licenses are clipped at their revocation instant, so any uncovered piece of
    the window means the screening can never be verified — regardless of
    whether that piece is in the future. Returns ``None`` only when the whole
    booked window is currently covered.
    """
    release = conn.execute(
        "SELECT * FROM releases WHERE id = ?", (booking["release_id"],)
    ).fetchone()
    if release is None:
        return booking["time_start"]
    if release["status"] == "stopped":
        stopped_at = release["stopped_at"] or booking["time_start"]
        return max(stopped_at, booking["time_start"])
    gaps = evaluate_coverage(
        conn,
        expand_version(conn, release["version_id"]),
        booking["region"],
        booking["time_start"],
        booking["time_end"],
    )
    if not gaps:
        return None
    return max(min(g.time_start for g in gaps), booking["time_start"])


def expire_stale_bookings(conn: sqlite3.Connection, now) -> List[sqlite3.Row]:
    """Invalidate pending bookings that can no longer happen.

    * the screening window ended before check-in;
    * revocation (or a stopped release) left the release unable to serve the
      booked window in full.

    The second case is immediate: a screening requires full coverage of its
    whole window, so once any part of that window is uncovered the reservation
    can never be verified — even if the uncovered instant lies in the future.
    The slot is released now. Only ``booked`` bookings are touched; checked-in
    history is never rewritten, and expired reservations never come back
    automatically.
    """
    now_iso = to_iso(ensure_utc(now))
    rows = conn.execute(
        "SELECT * FROM bookings WHERE status = ? ORDER BY id", (BOOKED,)
    ).fetchall()
    expired: List[sqlite3.Row] = []
    for booking in rows:
        if booking["time_end"] <= now_iso:
            lost_at = booking["time_end"]
            reason = "screening window ended before check-in"
        else:
            gap_start = _rights_lost_at(conn, booking)
            if gap_start is None:
                continue
            lost_at = now_iso
            reason = (
                "release cannot supply the booked window in full "
                f"(uncovered from {gap_start})"
            )
        cur = conn.execute(
            "UPDATE bookings SET status = ?, status_reason = ?, expired_at = ? "
            "WHERE id = ? AND status = ?",
            (EXPIRED, reason, lost_at, booking["id"], BOOKED),
        )
        if cur.rowcount:
            expired.append(get_booking(conn, booking["id"]))
    return expired


def check_in_booking(
    conn: sqlite3.Connection, booking_id: int, now
) -> Tuple[sqlite3.Row, sqlite3.Row]:
    """Verify a screening and consume exactly one slot.

    Allowed only while the clock is inside the booked screening window and the
    booking is still valid. The consumed pack is the one the reservation is
    matched to now (re-balancing happens transparently); it is recorded once
    and never rewritten afterwards.
    """
    now_iso = to_iso(ensure_utc(now))
    expire_stale_bookings(conn, now)
    booking = get_booking(conn, booking_id)
    if booking["status"] != BOOKED:
        raise ServiceError(
            f"booking {booking_id} is {booking['status']} and cannot be checked in",
            409,
        )
    if not (booking["time_start"] <= now_iso < booking["time_end"]):
        raise ServiceError(
            "check-in is only allowed inside the booked screening window", 409
        )

    release = conn.execute(
        "SELECT * FROM releases WHERE id = ?", (booking["release_id"],)
    ).fetchone()
    if release is not None:
        release = refresh_release(conn, release)
    if release is None or release["status"] != "active":
        raise ServiceError(
            "release is no longer able to supply the screening", 409
        )
    gaps = evaluate_coverage(
        conn,
        expand_version(conn, release["version_id"]),
        booking["region"],
        booking["time_start"],
        booking["time_end"],
    )
    if gaps:
        raise ServiceError(
            "release cannot supply the whole screening window: check-in refused",
            409,
        )

    # Re-match the pending reservations; take this booking's pack. The
    # matching is guaranteed to exist by the acceptance invariant.
    matched = _match_reservations(
        conn, prefer={booking["id"]: booking["origin_pack_id"]}
    )
    pack_id = matched.get(booking["id"]) if matched is not None else None
    if pack_id is None:
        raise ServiceError(
            "quota exhausted: no applicable pack has a free slot", 409
        )
    conn.execute(
        "UPDATE bookings SET status = ?, pack_id = ?, checked_in_at = ? "
        "WHERE id = ? AND status = ?",
        (CHECKED_IN, pack_id, now_iso, booking_id, BOOKED),
    )
    return get_booking(conn, booking_id), get_pack(conn, pack_id)


# ----------------------------------------------------------------- reads ----


def list_bookings(
    conn: sqlite3.Connection,
    status: Optional[str] = None,
    release_id: Optional[int] = None,
    pack_id: Optional[int] = None,
    region: Optional[str] = None,
) -> List[sqlite3.Row]:
    sql = "SELECT * FROM bookings WHERE 1=1"
    params: list = []
    if status:
        sql += " AND status = ?"
        params.append(status)
    if release_id is not None:
        sql += " AND release_id = ?"
        params.append(release_id)
    if pack_id is not None:
        # Checked-in bookings report the pack that actually consumed the slot;
        # pending ones report their currently preferred pack.
        sql += " AND COALESCE(pack_id, origin_pack_id) = ?"
        params.append(pack_id)
    if region:
        sql += " AND region = ?"
        params.append(region)
    sql += " ORDER BY id"
    return conn.execute(sql, params).fetchall()


def list_packs(
    conn: sqlite3.Connection, region: Optional[str] = None
) -> List[sqlite3.Row]:
    if region:
        return conn.execute(
            "SELECT DISTINCT p.* FROM quota_packs p "
            "JOIN quota_pack_regions r ON r.pack_id = p.id "
            "WHERE r.region = ? ORDER BY p.id",
            (region,),
        ).fetchall()
    return conn.execute("SELECT * FROM quota_packs ORDER BY id").fetchall()


def checked_in_bookings(conn: sqlite3.Connection, pack_id: int) -> List[sqlite3.Row]:
    """Verified screenings charged to a pack, in check-in order."""
    return conn.execute(
        "SELECT * FROM bookings WHERE pack_id = ? AND status = ? "
        "ORDER BY checked_in_at, id",
        (pack_id, CHECKED_IN),
    ).fetchall()


def slot_number(conn: sqlite3.Connection, booking: sqlite3.Row) -> int:
    """1-based index of the slot this checked-in booking occupies on its pack."""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM bookings WHERE pack_id = ? AND status = ? "
        "AND (checked_in_at < ? OR (checked_in_at = ? AND id <= ?))",
        (
            booking["pack_id"],
            CHECKED_IN,
            booking["checked_in_at"],
            booking["checked_in_at"],
            booking["id"],
        ),
    ).fetchone()
    return row["c"]
