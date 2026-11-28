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
