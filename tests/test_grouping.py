"""Tests for the time-gap pseudo-thread segmentation used by collectors for
non-threaded message streams (SPEC.md §3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from quietdesk.tasks.grouping import segment_by_time_gap


class _Message:
    def __init__(self, ts):
        self.ts = ts


def _t(minutes: int) -> datetime:
    return datetime(2026, 7, 17, 9, 0, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def test_empty_input_returns_no_segments():
    assert segment_by_time_gap([]) == []


def test_single_message_is_its_own_segment():
    messages = [_Message(_t(0))]
    segments = segment_by_time_gap(messages, gap_minutes=45)
    assert segments == [messages]


def test_all_messages_within_gap_form_one_segment():
    messages = [_Message(_t(0)), _Message(_t(10)), _Message(_t(20))]
    segments = segment_by_time_gap(messages, gap_minutes=45)
    assert len(segments) == 1
    assert segments[0] == messages


def test_splits_into_multiple_segments_on_large_gaps():
    messages = [_Message(_t(0)), _Message(_t(10)), _Message(_t(100)), _Message(_t(105))]
    segments = segment_by_time_gap(messages, gap_minutes=45)
    assert len(segments) == 2
    assert len(segments[0]) == 2
    assert len(segments[1]) == 2


def test_sorts_out_of_chronological_order_input():
    m_late, m_early, m_mid = _Message(_t(20)), _Message(_t(0)), _Message(_t(10))
    segments = segment_by_time_gap([m_late, m_early, m_mid], gap_minutes=45)
    assert len(segments) == 1
    assert [m.ts for m in segments[0]] == [_t(0), _t(10), _t(20)]


def test_gap_exactly_at_threshold_does_not_split():
    messages = [_Message(_t(0)), _Message(_t(45))]
    segments = segment_by_time_gap(messages, gap_minutes=45)
    assert len(segments) == 1


def test_gap_just_over_threshold_splits():
    messages = [_Message(_t(0)), _Message(_t(46))]
    segments = segment_by_time_gap(messages, gap_minutes=45)
    assert len(segments) == 2


def test_default_gap_minutes_is_45():
    messages = [_Message(_t(0)), _Message(_t(44))]
    assert len(segment_by_time_gap(messages)) == 1
    messages_far = [_Message(_t(0)), _Message(_t(46))]
    assert len(segment_by_time_gap(messages_far)) == 2
