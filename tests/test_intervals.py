"""Unit tests for half-open interval math."""

from app.intervals import merge, merge_times, subtract


def test_merge_adjacent_and_overlapping():
    assert merge([(5, 10), (0, 5)]) == [(0, 10)]
    assert merge([(0, 4), (3, 8), (10, 12)]) == [(0, 8), (10, 12)]
    assert merge([]) == []


def test_subtract_finds_gaps():
    assert subtract((0, 10), [(2, 4), (7, 8)]) == [(0, 2), (4, 7), (8, 10)]
    assert subtract((0, 10), [(0, 10)]) == []
    assert subtract((0, 10), []) == [(0, 10)]
    assert subtract((3, 6), [(0, 4), (5, 20)]) == [(4, 5)]


def test_merge_times_adjacent():
    t1, t2, t3 = "2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00", "2026-01-03T00:00:00+00:00"
    assert merge_times([(t1, t2), (t2, t3)]) == [(t1, t3)]
