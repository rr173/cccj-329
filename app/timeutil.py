"""UTC datetime helpers.

All instants are normalized to timezone-aware UTC datetimes and stored as
ISO-8601 text. Normalized UTC ISO strings sort lexicographically in the same
order as the instants they represent, which is what every SQL comparison in
this project relies on.
"""

from __future__ import annotations

from datetime import datetime, timezone

# Tests can pin the service clock by assigning a tz-aware datetime here.
# Production code always goes through now_utc(), never calls datetime.now().
_now_override = None


def now_utc() -> datetime:
    if _now_override is not None:
        return _now_override
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        # Naive input is interpreted as UTC rather than rejected.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
