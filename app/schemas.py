"""Pydantic request / response models."""

from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class LicenseIn(BaseModel):
    track_id: str = Field(..., min_length=1)
    frame_start: int = Field(..., ge=0)
    frame_end: int = Field(..., ge=1)  # exclusive
    region: str = Field(..., min_length=1)
    time_start: datetime
    time_end: datetime

    @field_validator("frame_end")
    @classmethod
    def _frame_range(cls, v: int, info) -> int:
        start = info.data.get("frame_start")
        if start is not None and v <= start:
            raise ValueError("frame_end must be greater than frame_start (half-open)")
        return v

    @field_validator("time_end")
    @classmethod
    def _time_range(cls, v: datetime, info) -> datetime:
        start = info.data.get("time_start")
        if start is not None and v <= start:
            raise ValueError("time_end must be greater than time_start (half-open)")
        return v


class LicenseOut(BaseModel):
    id: int
    track_id: str
    frame_start: int
    frame_end: int
    region: str
    time_start: datetime
    time_end: datetime
    revoked_at: Optional[datetime]
    revoked_commit_at: Optional[datetime]
    created_at: datetime


class RevokeIn(BaseModel):
    effective_at: Optional[datetime] = None  # default: now; must not be in the past


class SegmentIn(BaseModel):
    source_type: Literal["raw", "edit"]
    track_id: Optional[str] = None
    source_version_id: Optional[int] = None
    src_in: int = Field(..., ge=0)
    src_out: int = Field(..., ge=1)


class VersionIn(BaseModel):
    name: str = Field(..., min_length=1)
    segments: List[SegmentIn]


class SegmentOut(BaseModel):
    position: int
    source_type: str
    track_id: Optional[str]
    source_version_id: Optional[int]
    src_in: int
    src_out: int


class ResolvedSpanOut(BaseModel):
    """A frame range of the final cut resolved down to a raw track."""

    edit_frame_start: int
    edit_frame_end: int
    track_id: str
    track_frame_start: int
    track_frame_end: int


class VersionOut(BaseModel):
    id: int
    name: str
    status: str
    length_frames: int
    created_at: datetime
    finalized_at: Optional[datetime]
    segments: List[SegmentOut]


class GapOut(BaseModel):
    """One uncovered piece of the request, located on the cut and on raw material."""

    edit_frame_start: int
    edit_frame_end: int
    time_start: datetime
    time_end: datetime
    raw_locations: List[ResolvedSpanOut]


class CoverageReport(BaseModel):
    complete: bool
    gaps: List[GapOut]


class ReleaseIn(BaseModel):
    version_id: int
    region: str = Field(..., min_length=1)
    time_start: datetime
    time_end: datetime

    @field_validator("time_end")
    @classmethod
    def _range(cls, v: datetime, info) -> datetime:
        start = info.data.get("time_start")
        if start is not None and v <= start:
            raise ValueError("time_end must be greater than time_start (half-open)")
        return v


class ReleaseOut(BaseModel):
    id: int
    version_id: int
    region: str
    time_start: datetime
    time_end: datetime
    status: str
    created_at: datetime
    stopped_at: Optional[datetime]
    scheduled_stop_at: Optional[datetime]
    stop_note: Optional[str]
    servable: bool = False


class RecheckOut(BaseModel):
    release_id: int
    action: Literal["kept", "stopped", "scheduled_stop"]
    stopped_at: Optional[datetime] = None
    note: Optional[str] = None
    gaps: Optional[List[GapOut]] = None


# ---------------------------------------------------------------- quotas ----


class QuotaPackIn(BaseModel):
    name: Optional[str] = None
    total_slots: int = Field(..., ge=1)
    regions: List[str] = Field(..., min_length=1)
    time_start: datetime
    time_end: datetime

    @field_validator("regions")
    @classmethod
    def _regions(cls, v: List[str]) -> List[str]:
        cleaned = [r.strip() for r in v if r.strip()]
        if not cleaned:
            raise ValueError("regions must contain at least one non-empty region")
        return cleaned

    @field_validator("time_end")
    @classmethod
    def _range(cls, v: datetime, info) -> datetime:
        start = info.data.get("time_start")
        if start is not None and v <= start:
            raise ValueError("time_end must be greater than time_start (half-open)")
        return v


class QuotaPackOut(BaseModel):
    id: int
    name: Optional[str]
    total_slots: int
    regions: List[str]
    time_start: datetime
    time_end: datetime
    created_at: datetime
    checked_in_slots: int
    pending_slots: int
    free_slots: int


class BookingIn(BaseModel):
    release_id: int
    time_start: datetime
    time_end: datetime

    @field_validator("time_end")
    @classmethod
    def _range(cls, v: datetime, info) -> datetime:
        start = info.data.get("time_start")
        if start is not None and v <= start:
            raise ValueError("time_end must be greater than time_start (half-open)")
        return v


class BookingOut(BaseModel):
    id: int
    release_id: int
    version_id: int
    region: str
    time_start: datetime
    time_end: datetime
    status: Literal["booked", "checked_in", "cancelled", "expired"]
    origin_pack_id: int
    pack_id: Optional[int]
    checked_in_at: Optional[datetime]
    cancelled_at: Optional[datetime]
    expired_at: Optional[datetime]
    status_reason: Optional[str]
    created_at: datetime


class CheckInOut(BaseModel):
    booking: BookingOut
    pack: QuotaPackOut
    slot_number: int  # 1-based slot index consumed on the pack


class PackUsageOut(BaseModel):
    pack_id: int
    name: Optional[str]
    total_slots: int
    checked_in_slots: int
    pending_slots: int
    free_slots: int
    checked_in_bookings: List[BookingOut]
