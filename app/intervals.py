"""Operations on half-open integer intervals [start, end)."""

from __future__ import annotations

from typing import Iterable, List, Sequence, Tuple

Interval = Tuple[int, int]


def merge(intervals: Iterable[Interval]) -> List[Interval]:
    """Merge overlapping or *adjacent* half-open intervals.

    Adjacent intervals (e.g. [0, 5) and [5, 10)) merge because together they
    cover every integer frame from 0 up to 10 without a gap.
    """
    result: List[Interval] = []
    for start, end in sorted(intervals):
        if result and start <= result[-1][1]:
            if end > result[-1][1]:
                result[-1] = (result[-1][0], end)
        else:
            result.append((start, end))
    return result


def subtract(interval: Interval, covered: Sequence[Interval]) -> List[Interval]:
    """Return the half-open sub-ranges of ``interval`` not in ``covered``.

    ``covered`` must be merged/non-overlapping and sorted.
    """
    start, end = interval
    gaps: List[Interval] = []
    cursor = start
    for cov_start, cov_end in covered:
        if cov_end <= cursor:
            continue
        if cov_start >= end:
            break
        if cov_start > cursor:
            gaps.append((cursor, min(cov_start, end)))
        cursor = max(cursor, cov_end)
        if cursor >= end:
            break
    if cursor < end:
        gaps.append((cursor, end))
    return gaps


def merge_times(ranges: Iterable[Tuple[object, object]]) -> List[Tuple[object, object]]:
    """Merge adjacent/overlapping half-open ranges of ordered values."""
    result: List[Tuple[object, object]] = []
    for start, end in sorted(ranges):
        if result and start <= result[-1][1]:
            if end > result[-1][1]:
                result[-1] = (result[-1][0], end)
        else:
            result.append((start, end))
    return result
