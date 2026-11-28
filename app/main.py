"""FastAPI application: documentary multi-region distribution backend."""

from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel

from . import licenses as license_service
from . import quotas as quota_service
from . import releases as release_service
from . import serialize
from .database import connect, init_db, write_tx
from .edits import ServiceError, create_version, expand_version, finalize_version, get_version
from .licenses import evaluate_coverage
from .schemas import (
    BookingIn,
    BookingOut,
    CheckInOut,
    CoverageReport,
    LicenseIn,
    LicenseOut,
    PackUsageOut,
    QuotaPackIn,
    QuotaPackOut,
    ReleaseIn,
    ReleaseOut,
    RecheckOut,
    RevokeIn,
    VersionIn,
    VersionOut,
)
from .timeutil import now_utc, parse_iso, to_iso

DB_PATH = os.environ.get("DOC_DISTRIBUTION_DB")


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect(DB_PATH)
    init_db(conn)
    conn.close()
    yield


app = FastAPI(
    title="Documentary Distribution Rights Service",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(ServiceError)
async def service_error_handler(request: Request, exc: ServiceError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


def get_conn() -> sqlite3.Connection:
    conn = connect(DB_PATH)
    init_db(conn)
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------- licenses ---


@app.post("/licenses", response_model=LicenseOut, status_code=201)
def add_license(payload: LicenseIn, conn: sqlite3.Connection = Depends(get_conn)):
    now_iso = to_iso(now_utc())
    with write_tx(conn):
        new_id = license_service.add_license(conn, payload.model_dump(), now_iso)
        row = conn.execute("SELECT * FROM licenses WHERE id = ?", (new_id,)).fetchone()
    return serialize.license_out(row)


@app.get("/licenses/{license_id}", response_model=LicenseOut)
def get_license(license_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute(
        "SELECT * FROM licenses WHERE id = ?", (license_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(f"license {license_id} does not exist", 404)
    return serialize.license_out(row)


@app.get("/licenses", response_model=List[LicenseOut])
def list_licenses(
    region: Optional[str] = None,
    track_id: Optional[str] = None,
    include_revoked: bool = True,
    conn: sqlite3.Connection = Depends(get_conn),
):
    sql = "SELECT * FROM licenses WHERE 1=1"
    params: list = []
    if region:
        sql += " AND region = ?"
        params.append(region)
    if track_id:
        sql += " AND track_id = ?"
        params.append(track_id)
    if not include_revoked:
        sql += " AND revoked_at IS NULL"
    sql += " ORDER BY id"
    return [serialize.license_out(r) for r in conn.execute(sql, params).fetchall()]


class RevokeResponse(BaseModel):
    license_id: int
    effective_at: str
    rechecks: List[RecheckOut]
    expired_bookings: List[BookingOut] = []


@app.post("/licenses/{license_id}/revoke", response_model=RevokeResponse)
def revoke_license(
    license_id: int,
    payload: RevokeIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    now = now_utc()
    with write_tx(conn):
        eff_iso = license_service.revoke_license(
            conn, license_id, payload.effective_at, now
        )
        rechecks = release_service.recheck_after_revocation(conn, eff_iso, to_iso(now))
        # Any pending booking whose release can no longer supply its window in
        # full (from the revocation instant on) lapses and frees its slot.
        expired = quota_service.expire_stale_bookings(conn, now)
        expired_out = [(r, serialize.booking_out(conn, r)) for r in expired]
    return RevokeResponse(
        license_id=license_id,
        effective_at=eff_iso,
        rechecks=[serialize.recheck_out(i) for i in rechecks],
        expired_bookings=[out for _, out in expired_out],
    )


# ----------------------------------------------------------------- versions ---


@app.post("/versions", response_model=VersionOut, status_code=201)
def create_edit_version(
    payload: VersionIn, conn: sqlite3.Connection = Depends(get_conn)
):
    now_iso = to_iso(now_utc())
    with write_tx(conn):
        new_id = create_version(
            conn, payload.name, [s.model_dump() for s in payload.segments], now_iso
        )
        row = get_version(conn, new_id)
        out = serialize.version_out(conn, row)
    return out


@app.post("/versions/{version_id}/finalize", response_model=VersionOut)
def finalize_edit_version(
    version_id: int, conn: sqlite3.Connection = Depends(get_conn)
):
    now_iso = to_iso(now_utc())
    with write_tx(conn):
        finalize_version(conn, version_id, now_iso)
        row = get_version(conn, version_id)
        out = serialize.version_out(conn, row)
    return out


@app.get("/versions", response_model=List[VersionOut])
def list_versions(conn: sqlite3.Connection = Depends(get_conn)):
    rows = conn.execute("SELECT * FROM edit_versions ORDER BY id").fetchall()
    return [serialize.version_out(conn, r) for r in rows]


@app.get("/versions/{version_id}", response_model=VersionOut)
def get_edit_version(version_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    row = get_version(conn, version_id)
    return serialize.version_out(conn, row)


class ResolvedVersion(BaseModel):
    version_id: int
    length_frames: int
    spans: List[dict]


@app.get("/versions/{version_id}/resolved")
def resolved_version(version_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    """Full expansion to raw-track spans with cut-frame offsets."""
    version = get_version(conn, version_id)
    spans = expand_version(conn, version_id)
    offset = 0
    items = []
    for span in spans:
        length = span.end - span.start
        items.append(
            {
                "edit_frame_start": offset,
                "edit_frame_end": offset + length,
                "track_id": span.track_id,
                "track_frame_start": span.start,
                "track_frame_end": span.end,
            }
        )
        offset += length
    return {"version_id": version_id, "length_frames": version["length_frames"], "spans": items}


@app.get("/versions/{version_id}/gaps", response_model=CoverageReport)
def version_gaps(
    version_id: int,
    region: str,
    time_start: str,
    time_end: str,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """All coverage gaps of a (finalized) cut for region + broadcast window."""
    get_version(conn, version_id)  # 404 if unknown
    spans = expand_version(conn, version_id)
    gaps = evaluate_coverage(
        conn,
        spans,
        region,
        parse_iso(time_start),
        parse_iso(time_end),
    )
    return CoverageReport(complete=not gaps, gaps=serialize.gaps_out(gaps))


# ----------------------------------------------------------------- releases ---


@app.post("/releases", response_model=ReleaseOut, status_code=201)
def create_release(
    payload: ReleaseIn, conn: sqlite3.Connection = Depends(get_conn)
):
    now_iso = to_iso(now_utc())
    with write_tx(conn):
        result = release_service.create_release(conn, payload.model_dump(), now_iso)
        row = conn.execute(
            "SELECT * FROM releases WHERE id = ?", (result.release_id,)
        ).fetchone()
        out = serialize.release_out(row, now_iso)
    return out


@app.get("/releases", response_model=List[ReleaseOut])
def list_releases(
    status: Optional[str] = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    now_iso = to_iso(now_utc())
    with write_tx(conn):
        rows = conn.execute(
            "SELECT * FROM releases ORDER BY id",
        ).fetchall()
        refreshed = [release_service.refresh_release(conn, r) for r in rows]
        out = [
            serialize.release_out(r, now_iso)
            for r in refreshed
            if status is None or r["status"] == status
        ]
    return out


@app.get("/releases/{release_id}", response_model=ReleaseOut)
def get_release(release_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute(
        "SELECT * FROM releases WHERE id = ?", (release_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(f"release {release_id} does not exist", 404)
    now_iso = to_iso(now_utc())
    with write_tx(conn):
        row = release_service.refresh_release(conn, row)
        out = serialize.release_out(row, now_iso)
    return out


@app.post("/releases/{release_id}/recheck", response_model=RecheckOut)
def manual_recheck(release_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    now = now_utc()
    with write_tx(conn):
        row = conn.execute(
            "SELECT * FROM releases WHERE id = ?", (release_id,)
        ).fetchone()
        if row is None:
            raise ServiceError(f"release {release_id} does not exist", 404)
        gaps = release_service.recheck_release(conn, row, now=now)
        now_iso = to_iso(now)
        if not gaps:
            action = "kept"
        elif min(g.time_start for g in gaps) <= now_iso:
            action = "stopped"
        else:
            action = "scheduled_stop"
        item = {
            "release_id": release_id,
            "action": action,
            "gaps": gaps,
        }
        out = serialize.recheck_out(item)
    return out


class StopEventOut(BaseModel):
    id: int
    release_id: int
    stopped_at: str
    note: str
    created_at: str


@app.get("/releases/{release_id}/events", response_model=List[StopEventOut])
def release_events(release_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    get_release_row = conn.execute(
        "SELECT id FROM releases WHERE id = ?", (release_id,)
    ).fetchone()
    if get_release_row is None:
        raise ServiceError(f"release {release_id} does not exist", 404)
    rows = conn.execute(
        "SELECT * FROM release_stop_events WHERE release_id = ? ORDER BY id",
        (release_id,),
    ).fetchall()
    return [
        StopEventOut(
            id=r["id"],
            release_id=r["release_id"],
            stopped_at=r["stopped_at"],
            note=r["note"],
            created_at=r["created_at"],
        )
        for r in rows
    ]


# ------------------------------------------------------------ quota packs ---


@app.post("/quota-packs", response_model=QuotaPackOut, status_code=201)
def create_quota_pack(
    payload: QuotaPackIn, conn: sqlite3.Connection = Depends(get_conn)
):
    now_iso = to_iso(now_utc())
    with write_tx(conn):
        pack_id = quota_service.add_quota_pack(
            conn,
            {
                "name": payload.name,
                "total_slots": payload.total_slots,
                "regions": payload.regions,
                "time_start": payload.time_start,
                "time_end": payload.time_end,
            },
            now_iso,
        )
        out = serialize.pack_out(conn, quota_service.get_pack(conn, pack_id))
    return out


@app.get("/quota-packs", response_model=List[QuotaPackOut])
def list_quota_packs(
    region: Optional[str] = None, conn: sqlite3.Connection = Depends(get_conn)
):
    with write_tx(conn):
        release_service.refresh_all_active(conn)
        quota_service.expire_stale_bookings(conn, now_utc())
        rows = quota_service.list_packs(conn, region)
        pending = quota_service.pending_counts(conn)
    return [serialize.pack_out(conn, r, pending) for r in rows]


@app.get("/quota-packs/{pack_id}", response_model=QuotaPackOut)
def get_quota_pack(pack_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    with write_tx(conn):
        release_service.refresh_all_active(conn)
        quota_service.expire_stale_bookings(conn, now_utc())
        row = quota_service.get_pack(conn, pack_id)
        pending = quota_service.pending_counts(conn)
    return serialize.pack_out(conn, row, pending)


@app.get("/quota-packs/{pack_id}/usage", response_model=PackUsageOut)
def quota_pack_usage(pack_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    """Slots verified (checked in) against this pack, and by which screenings."""
    pack = quota_service.get_pack(conn, pack_id)
    with write_tx(conn):
        # Lazy expiry keeps pending counts reliable on plain reads.
        release_service.refresh_all_active(conn)
        quota_service.expire_stale_bookings(conn, now_utc())
        checked_in = quota_service.checked_in_bookings(conn, pack_id)
        pending = quota_service.pending_counts(conn).get(pack_id, 0)
    bookings = [serialize.booking_out(conn, r) for r in checked_in]
    return PackUsageOut(
        pack_id=pack_id,
        name=pack["name"],
        total_slots=pack["total_slots"],
        checked_in_slots=len(bookings),
        pending_slots=pending,
        free_slots=max(0, pack["total_slots"] - len(bookings) - pending),
        checked_in_bookings=bookings,
    )


# --------------------------------------------------------------- bookings ---


def _get_booking_row(conn: sqlite3.Connection, booking_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM bookings WHERE id = ?", (booking_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(f"booking {booking_id} does not exist", 404)
    return row


@app.post("/bookings", response_model=BookingOut, status_code=201)
def create_booking(
    payload: BookingIn, conn: sqlite3.Connection = Depends(get_conn)
):
    now = now_utc()
    with write_tx(conn):
        # Lazily re-check releases first, so a release that already lost its
        # rights (even if nobody queried it yet) cannot be booked.
        release_service.refresh_all_active(conn)
        quota_service.expire_stale_bookings(conn, now)
        booking_id = quota_service.create_booking(
            conn, payload.model_dump(), now
        )
        row = _get_booking_row(conn, booking_id)
        out = serialize.booking_out(conn, row)
    return out


@app.get("/bookings", response_model=List[BookingOut])
def list_bookings(
    status: Optional[str] = None,
    release_id: Optional[int] = None,
    pack_id: Optional[int] = None,
    region: Optional[str] = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    now = now_utc()
    with write_tx(conn):
        release_service.refresh_all_active(conn)
        quota_service.expire_stale_bookings(conn, now)
        rows = quota_service.list_bookings(
            conn,
            status=status,
            release_id=release_id,
            pack_id=pack_id,
            region=region,
        )
        out = [serialize.booking_out(conn, r) for r in rows]
    return out


@app.get("/bookings/{booking_id}", response_model=BookingOut)
def get_booking(booking_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    now = now_utc()
    with write_tx(conn):
        release_service.refresh_all_active(conn)
        quota_service.expire_stale_bookings(conn, now)
        row = _get_booking_row(conn, booking_id)
        out = serialize.booking_out(conn, row)
    return out


@app.post("/bookings/{booking_id}/cancel", response_model=BookingOut)
def cancel_booking(booking_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    now = now_utc()
    with write_tx(conn):
        quota_service.expire_stale_bookings(conn, now)
        row = quota_service.cancel_booking(conn, booking_id, now)
        out = serialize.booking_out(conn, row)
    return out


@app.post("/bookings/{booking_id}/check-in", response_model=CheckInOut)
def check_in_booking(booking_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    """Verify a screening inside its booked window; consume one pack slot."""
    now = now_utc()
    with write_tx(conn):
        row, pack = quota_service.check_in_booking(conn, booking_id, now)
        booking_out = serialize.booking_out(conn, row)
        pack_out = serialize.pack_out(conn, pack)
        slot = quota_service.slot_number(conn, row)
    return CheckInOut(booking=booking_out, pack=pack_out, slot_number=slot)


@app.get("/health")
def health():
    return {"status": "ok"}
