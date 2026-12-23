"""Expand a recurring reservation rule without querying or writing bookings."""

from calendar import monthrange
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import pairwise

from esb.models.reservation_series import ReservationSeries
from esb.utils.exceptions import InvalidLocalTime, ValidationError
from esb.utils.timezones import local_datetime_to_utc, to_utc_naive, utc_naive_to_local


@dataclass(frozen=True, slots=True)
class ScheduledOccurrence:
    original_local_date: date
    starts_at: datetime
    ends_at: datetime


# Overlaps between two recurring rules are only checked this far ahead.
SERIES_CONFLICT_HORIZON = timedelta(days=183)
SELF_OVERLAP_HORIZON = timedelta(days=730)


def iter_occurrences(
    series: ReservationSeries, window_start: datetime, window_end: datetime,
    *, excluded_dates: Collection[date] = (), reverse: bool = False,
) -> Iterator[ScheduledOccurrence]:
    """Yield base occurrences overlapping a UTC-naive, half-open window.

    The first booking must have valid UTC endpoints. Later DST gaps, folds and
    occurrences beyond the representable UTC range are omitted.
    """
    if window_start.tzinfo is not None or window_end.tzinfo is not None:
        raise ValidationError("Recurrence windows must use UTC-naive datetimes.")
    first_occurrence = _first_occurrence(series)
    duration = first_occurrence.ends_at - first_occurrence.starts_at
    if window_start >= window_end:
        return

    lookback = min(duration, window_start - datetime.min)
    first_day = max(series.starts_on, _local_date(window_start - lookback))
    last_day = min(_last_possible_date(series), _local_date(window_end))
    if first_day > last_day:
        return

    cutoffs = _series_cutoffs(series)
    for local_date in _matching_dates(series.starts_on, series.pattern, first_day, last_day, reverse=reverse):
        if local_date in excluded_dates:
            continue
        try:
            occurrence = (
                first_occurrence if local_date == series.starts_on
                else _occurrence_on(local_date, series.start_time, duration)
            )
        except InvalidLocalTime:
            continue
        except OverflowError:
            # Later matching dates also fall beyond the representable UTC range.
            if not reverse:
                return
            continue
        if (
            occurrence.starts_at < window_end and occurrence.ends_at > window_start
            and not _after_cutoff(cutoffs, occurrence)
        ):
            yield occurrence


def _series_cutoffs(series: ReservationSeries) -> list[tuple[date, datetime | None]]:
    cutoffs = [
        (date.fromisoformat(item["day"]), datetime.fromisoformat(item["at"]))
        for item in series.previous_cutoffs or ()
    ]
    if series.cutoff_on is not None:
        cutoffs.append((series.cutoff_on, series.truncated_at))
    return cutoffs


def _after_cutoff(cutoffs: list[tuple[date, datetime | None]], occurrence: ScheduledOccurrence) -> bool:
    return any(
        occurrence.original_local_date >= day and (cut_at is None or occurrence.starts_at > cut_at)
        for day, cut_at in cutoffs
    )


def _last_possible_date(series: ReservationSeries) -> date:
    last_day = series.ends_on or date.max
    if series.cutoff_on is None:
        return last_day
    before_cutoff = date.fromordinal(max(date.min.toordinal(), series.cutoff_on.toordinal() - 1))
    if series.truncated_at is not None:
        before_cutoff = max(before_cutoff, _local_date(series.truncated_at))
    return min(last_day, before_cutoff)


def scheduled_occurrence_on(series: ReservationSeries, day: date, *, include_cutoff: bool = False):
    """Resolve an original local date to its base interval."""
    if day < series.starts_on or (series.ends_on is not None and day > series.ends_on):
        return None
    if not next(_matching_dates(series.starts_on, series.pattern, day, day), None):
        return None
    try:
        occurrence = _occurrence_on(day, series.start_time, timedelta(minutes=series.duration_minutes))
    except (InvalidLocalTime, OverflowError):
        return None
    return occurrence if include_cutoff or not _after_cutoff(_series_cutoffs(series), occurrence) else None


def series_window(series: ReservationSeries) -> tuple[datetime, datetime]:
    """Return a UTC window covering all possible intervals, including the last day's spillover."""
    first = _first_occurrence(series)
    return first.starts_at, _end_bound(_last_possible_date(series), series.duration_minutes)


def first_series_overlap(
    first: ReservationSeries,
    second: ReservationSeries,
    *,
    now: datetime,
    first_excluded: Collection[date] = (),
    second_excluded: Collection[date] = (),
) -> tuple[ScheduledOccurrence, ScheduledOccurrence] | None:
    """Find the first overlapping pair within six months of both rules being live."""
    first_start, first_end = series_window(first)
    second_start, second_end = series_window(second)
    starts_at = max(first_start, second_start, now)
    ends_at = min(first_end, second_end, _horizon_end(starts_at, SERIES_CONFLICT_HORIZON))
    left = iter_occurrences(first, starts_at, ends_at, excluded_dates=first_excluded)
    right = iter_occurrences(second, starts_at, ends_at, excluded_dates=second_excluded)
    left_slot, right_slot = next(left, None), next(right, None)
    while left_slot is not None and right_slot is not None:
        if left_slot.starts_at < right_slot.ends_at and right_slot.starts_at < left_slot.ends_at:
            return left_slot, right_slot
        if left_slot.ends_at <= right_slot.ends_at:
            left_slot = next(left, None)
        else:
            right_slot = next(right, None)
    return None


def first_self_overlap(series: ReservationSeries) -> tuple[ScheduledOccurrence, ScheduledOccurrence] | None:
    """Check a rule against itself over its first two years."""
    # These patterns are at least a week apart in wall time, and UTC offsets differ by less than two days.
    if series.duration_minutes <= 5 * 24 * 60:
        return None
    starts_at, ends_at = series_window(series)
    ends_at = min(ends_at, _horizon_end(starts_at, SELF_OVERLAP_HORIZON))
    for previous, occurrence in pairwise(iter_occurrences(series, starts_at, ends_at)):
        if previous.ends_at > occurrence.starts_at:
            return previous, occurrence
    return None


def _horizon_end(starts_at: datetime, horizon: timedelta) -> datetime:
    try:
        return starts_at + horizon
    except OverflowError:
        return datetime.max


def _first_occurrence(series: ReservationSeries) -> ScheduledOccurrence:
    if series.pattern not in ("weekly", "monthly_by_date", "monthly_by_weekday"):
        raise ValidationError("Invalid reservation repeat pattern.")
    if series.duration_minutes <= 0:
        raise ValidationError("Reservation duration must be positive.")
    if series.start_time.tzinfo is not None:
        raise ValidationError("Reservation start time must be a local wall time.")
    if series.ends_on is not None and series.ends_on < series.starts_on:
        raise ValidationError("Reservation series end date cannot precede its first date.")
    try:
        duration = timedelta(minutes=series.duration_minutes)
        return _occurrence_on(series.starts_on, series.start_time, duration)
    except OverflowError as error:
        raise ValidationError("First occurrence is outside the supported date range.") from error


def _end_bound(local_date: date, duration_minutes: int) -> datetime:
    try:
        # Timezone offsets are below 24 hours, so this covers the last local start.
        return datetime.combine(local_date, time.max) + timedelta(days=1, minutes=duration_minutes)
    except OverflowError:
        return datetime.max


def _local_date(utc_value: datetime) -> date:
    try:
        return utc_naive_to_local(utc_value).date()
    except OverflowError:
        # New York's offset can cross the lower date boundary.
        return date.min


def _occurrence_on(local_date: date, start_time: time, duration: timedelta) -> ScheduledOccurrence:
    starts_at = to_utc_naive(local_datetime_to_utc(local_date, start_time))
    return ScheduledOccurrence(local_date, starts_at, starts_at + duration)


def _matching_dates(anchor: date, pattern: str, first_day: date, last_day: date, *, reverse=False) -> Iterator[date]:
    if pattern == "weekly":
        offset = (anchor.weekday() - first_day.weekday()) % 7
        weekdays = range(first_day.toordinal() + offset, last_day.toordinal() + 1, 7)
        for ordinal in reversed(weekdays) if reverse else weekdays:
            yield date.fromordinal(ordinal)
        return

    months = range(first_day.year * 12 + first_day.month - 1, last_day.year * 12 + last_day.month)
    for month_index in reversed(months) if reverse else months:
        year, zero_based_month = divmod(month_index, 12)
        month = zero_based_month + 1
        first_weekday, days_in_month = monthrange(year, month)
        if pattern == "monthly_by_date":
            day = min(anchor.day, days_in_month)
        else:
            weeks = (anchor.day - 1) // 7
            day = 1 + (anchor.weekday() - first_weekday) % 7 + 7 * weeks
            if day > days_in_month:
                day -= 7
        candidate = date(year, month, day)
        if first_day <= candidate <= last_day:
            yield candidate
