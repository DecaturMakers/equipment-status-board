from datetime import date, datetime, time, timedelta

import pytest

from esb.models import ReservationSeries
from esb.services import reservation_recurrence
from esb.services.reservation_recurrence import (
    ScheduledOccurrence,
    first_self_overlap,
    SERIES_CONFLICT_HORIZON,
    first_series_overlap,
    iter_occurrences,
)
from esb.utils.exceptions import ValidationError
from esb.utils.timezones import local_date_range_to_utc, utc_naive_to_local


NOW = datetime(2027, 1, 1)


def _series(starts_on, **overrides):
    return ReservationSeries(**({
        "starts_on": starts_on,
        "start_time": time(18),
        "duration_minutes": 60,
        "pattern": "weekly",
    } | overrides))


@pytest.mark.parametrize(("year", "last_day"), [(2027, 28), (2028, 29)])
def test_monthly_date_falls_back_then_returns_to_anchor(year, last_day):
    series = _series(date(year, 1, 31), pattern="monthly_by_date")
    occurrences = iter_occurrences(series, datetime(year, 1, 1), datetime(year, 4, 2))

    assert [occurrence.original_local_date for occurrence in occurrences] == [
        date(year, 1, 31), date(year, 2, last_day), date(year, 3, 31),
    ]


@pytest.mark.parametrize(
    ("anchor", "expected"),
    [
        (date(2027, 3, 1), [date(2027, 3, 1), date(2027, 4, 5), date(2027, 5, 3)]),
        (date(2027, 3, 22), [date(2027, 3, 22), date(2027, 4, 26), date(2027, 5, 24)]),
        (date(2027, 3, 29), [date(2027, 3, 29), date(2027, 4, 26), date(2027, 5, 31)]),
    ],
)
def test_monthly_weekday_preserves_ordinal_or_uses_last_match(anchor, expected):
    series = _series(anchor, pattern="monthly_by_weekday")
    occurrences = iter_occurrences(series, datetime(2027, 3, 1), datetime(2027, 6, 2))

    assert [occurrence.original_local_date for occurrence in occurrences] == expected


@pytest.mark.parametrize(
    ("first_date", "utc_hours"),
    [(date(2027, 3, 7), [23, 22]), (date(2027, 10, 31), [22, 23])],
)
def test_weekly_time_stays_local_across_dst(first_date, utc_hours):
    series = _series(first_date)
    start = datetime.combine(first_date, time.min)
    occurrences = list(iter_occurrences(series, start, start + timedelta(days=9)))

    assert [occurrence.starts_at.hour for occurrence in occurrences] == utc_hours
    assert [utc_naive_to_local(occurrence.starts_at).time() for occurrence in occurrences] == [time(18), time(18)]


@pytest.mark.parametrize(
    ("invalid_date", "start_time", "message"),
    [
        (date(2027, 3, 14), time(2, 30), "does not exist"),
        (date(2027, 11, 7), time(1, 30), "ambiguous"),
    ],
)
def test_invalid_first_start_is_rejected_and_later_invalid_start_is_skipped(invalid_date, start_time, message):
    window_start = datetime.combine(invalid_date - timedelta(days=7), time.min)
    window_end = window_start + timedelta(days=16)
    invalid_series = _series(invalid_date, start_time=start_time)
    with pytest.raises(ValidationError, match=message):
        list(iter_occurrences(invalid_series, window_start, window_end))

    valid_series = _series(window_start.date(), start_time=start_time)
    occurrences = iter_occurrences(valid_series, window_start, window_end)
    assert [occurrence.original_local_date for occurrence in occurrences] == [
        invalid_date - timedelta(days=7), invalid_date + timedelta(days=7),
    ]


def test_future_conversion_errors_other_than_dst_are_reported(monkeypatch):
    series = _series(date(2027, 6, 1))
    original_convert = reservation_recurrence.local_datetime_to_utc

    def convert(local_date, start_time):
        if local_date == date(2027, 6, 8):
            raise ValidationError("Unexpected conversion error.")
        return original_convert(local_date, start_time)

    monkeypatch.setattr(reservation_recurrence, "local_datetime_to_utc", convert)
    with pytest.raises(ValidationError, match="Unexpected conversion error"):
        list(iter_occurrences(series, datetime(2027, 6, 8), datetime(2027, 6, 9)))


def test_elapsed_duration_spans_the_clock_change():
    series = _series(date(2027, 3, 14), start_time=time(1, 30), duration_minutes=120)
    occurrence, = iter_occurrences(series, datetime(2027, 3, 14), datetime(2027, 3, 15))

    assert occurrence.starts_at == datetime(2027, 3, 14, 6, 30)
    assert occurrence.ends_at == datetime(2027, 3, 14, 8, 30)
    assert utc_naive_to_local(occurrence.ends_at).time() == time(4, 30)


def test_last_overnight_booking_overlaps_both_days_but_not_adjacent_intervals():
    starts_on = date(2027, 6, 1)
    next_day = starts_on + timedelta(days=1)
    series = _series(starts_on, ends_on=starts_on, start_time=time(23), duration_minutes=120)
    occurrence = ScheduledOccurrence(starts_on, datetime(2027, 6, 2, 3), datetime(2027, 6, 2, 5))

    assert list(iter_occurrences(series, *local_date_range_to_utc(starts_on, starts_on))) == [occurrence]
    assert list(iter_occurrences(series, *local_date_range_to_utc(next_day, next_day))) == [occurrence]
    assert list(iter_occurrences(series, datetime(2027, 6, 2, 2), occurrence.starts_at)) == []
    assert list(iter_occurrences(series, occurrence.ends_at, datetime(2027, 6, 2, 6))) == []


def test_window_lookback_covers_bookings_longer_than_a_day():
    series = _series(date(2027, 6, 1), duration_minutes=3 * 24 * 60)
    occurrence, = iter_occurrences(series, datetime(2027, 6, 4), datetime(2027, 6, 5))

    assert occurrence.original_local_date == series.starts_on
    assert occurrence.ends_at == datetime(2027, 6, 4, 22)


@pytest.mark.parametrize(
    ("cutoff_on", "days"),
    [(None, [1, 8, 15]), (date(2027, 6, 15), [1, 8]), (date(2027, 6, 1), [])],
)
def test_inclusive_end_and_exclusive_cutoff(cutoff_on, days):
    series = _series(date(2027, 6, 1), ends_on=date(2027, 6, 15), cutoff_on=cutoff_on)
    occurrences = iter_occurrences(series, datetime(2027, 6, 1), datetime(2027, 7, 1))

    assert [occurrence.original_local_date.day for occurrence in occurrences] == days


def test_far_future_lookup_converts_only_anchor_and_dates_in_window(monkeypatch):
    anchor = date(2027, 1, 31)
    series = _series(anchor, pattern="monthly_by_date")
    requested_date = date(9900, 2, 28)
    converted = []
    original_convert = reservation_recurrence.local_datetime_to_utc

    def convert(local_date, start_time):
        converted.append(local_date)
        return original_convert(local_date, start_time)

    monkeypatch.setattr(reservation_recurrence, "local_datetime_to_utc", convert)
    occurrence, = iter_occurrences(series, datetime(9900, 2, 28), datetime(9900, 3, 1))

    assert occurrence.original_local_date == requested_date
    assert converted == [anchor, requested_date]


def test_lower_window_boundary_can_fall_before_first_representable_local_date():
    series = _series(date.min, start_time=time.min, cutoff_on=date.min)
    assert list(iter_occurrences(series, datetime.min, datetime(1, 1, 2))) == []

    series.cutoff_on = None
    occurrence, = iter_occurrences(series, datetime.min, datetime(1, 1, 2))
    assert occurrence.original_local_date == date.min
    assert list(iter_occurrences(series, datetime.min, datetime(1, 1, 1, 1))) == []


def test_upper_window_boundary_handles_last_month_and_unrepresentable_occurrences():
    series = _series(
        date(9999, 10, 31), start_time=time(18), duration_minutes=30, pattern="monthly_by_date",
    )
    occurrence, = iter_occurrences(series, datetime(9999, 12, 31), datetime.max)
    assert occurrence.original_local_date == date.max
    assert occurrence.ends_at == datetime(9999, 12, 31, 23, 30)

    series.duration_minutes = 120
    assert list(iter_occurrences(series, datetime(9999, 12, 31), datetime.max)) == []
    series.starts_on = date.max
    with pytest.raises(ValidationError, match="outside the supported date range"):
        list(iter_occurrences(series, datetime(9999, 12, 31), datetime.max))


@pytest.mark.parametrize(
    ("left_pattern", "right_pattern", "right_start"),
    [
        ("monthly_by_date", "monthly_by_weekday", date(2027, 3, 29)),
        ("monthly_by_date", "weekly", date(2027, 1, 1)),
        ("weekly", "weekly", date(2027, 1, 2)),
    ],
)
def test_finite_pair_sweep_matches_direct_expansion(left_pattern, right_pattern, right_start):
    ends_on = date(2027, 6, 30)
    left = _series(date(2027, 1, 31), ends_on=ends_on, pattern=left_pattern)
    right = _series(right_start, ends_on=ends_on, pattern=right_pattern)
    skipped_dates = {date(2027, 5, 31)}
    window = (datetime(2027, 1, 1), datetime(2027, 7, 2))
    right_occurrences = tuple(iter_occurrences(right, *window))
    expected = next((
        (first, second)
        for first in iter_occurrences(left, *window)
        for second in right_occurrences
        if first.original_local_date not in skipped_dates
        and first.starts_at < second.ends_at and second.starts_at < first.ends_at
    ), None)

    assert first_series_overlap(left, right, now=NOW, first_excluded=skipped_dates) == expected


def test_open_pair_finds_late_intersection_after_suppressed_first_matches():
    left = _series(date(2027, 6, 1))
    right_start = date(2600, 6, 1)
    right_start += timedelta(days=(left.starts_on.weekday() - right_start.weekday()) % 7)
    right = _series(right_start)
    overlap = first_series_overlap(
        left, right, now=NOW, second_excluded={right_start, right_start + timedelta(weeks=1)},
    )

    assert overlap is not None
    assert overlap[0].original_local_date == overlap[1].original_local_date == right_start + timedelta(weeks=2)


def test_pair_overlaps_beyond_six_months_are_ignored():
    series = _series(date(2027, 1, 1), pattern="monthly_by_date")
    skipped = {date(2027, month, 1) for month in range(1, 8)}
    assert SERIES_CONFLICT_HORIZON < timedelta(days=7 * 31)
    assert first_series_overlap(series, series, now=NOW, second_excluded=skipped) is None

    overlap = first_series_overlap(series, series, now=NOW, second_excluded=skipped - {date(2027, 6, 1)})
    assert overlap is not None
    assert overlap[0].original_local_date == date(2027, 6, 1)


def test_pair_window_starts_now_for_older_series():
    left = _series(date(2027, 1, 4))
    right = _series(date(2027, 1, 4), start_time=time(18, 30))

    overlap = first_series_overlap(left, right, now=datetime(2027, 9, 1))

    assert overlap is not None
    assert overlap[0].original_local_date == overlap[1].original_local_date == date(2027, 9, 6)


def test_overnight_and_spring_dst_can_create_overlaps():
    first = _series(date(2027, 6, 1), start_time=time(23), duration_minutes=120)
    second = _series(date(2027, 6, 2), start_time=time(0, 30))
    overlap = first_series_overlap(first, second, now=NOW)
    assert overlap is not None
    assert tuple(item.original_local_date for item in overlap) == (date(2027, 6, 1), date(2027, 6, 2))

    first = _series(date(2027, 3, 7), start_time=time(0, 30), duration_minutes=120)
    second = _series(date(2027, 3, 7), start_time=time(3))
    overlap = first_series_overlap(first, second, now=NOW)
    assert overlap is not None
    assert overlap[0].original_local_date == overlap[1].original_local_date == date(2027, 3, 14)


def test_self_overlap_respects_half_open_intervals_and_dst():
    series = _series(date(2027, 6, 1), ends_on=date(2027, 6, 8), duration_minutes=7 * 24 * 60)
    assert first_self_overlap(series) is None
    series.duration_minutes += 1
    assert first_self_overlap(series) is not None

    series.starts_on = date(2027, 3, 7)
    series.ends_on = date(2027, 3, 14)
    series.duration_minutes -= 1
    overlap = first_self_overlap(series)
    assert overlap is not None
    assert tuple(item.original_local_date for item in overlap) == (date(2027, 3, 7), date(2027, 3, 14))


def test_self_overlap_detects_spring_forward_beyond_six_months():
    series = _series(date(2027, 6, 1), duration_minutes=7 * 24 * 60)
    previous, following = first_self_overlap(series)
    assert following.original_local_date == date(2028, 3, 14)
    assert previous.ends_at - following.starts_at == timedelta(hours=1)


def test_self_overlap_checks_short_february_in_second_year():
    series = _series(date(2028, 1, 1), pattern="monthly_by_date", duration_minutes=29 * 24 * 60)
    previous, following = first_self_overlap(series)
    assert previous.original_local_date == date(2029, 2, 1)
    assert following.original_local_date == date(2029, 3, 1)
