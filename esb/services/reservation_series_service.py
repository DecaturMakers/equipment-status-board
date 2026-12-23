"""Evaluate recurring schedules and build an admin review before booking."""

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
from itertools import islice
import json

from sqlalchemy.orm import joinedload

from esb.extensions import db
from esb.models.equipment import Equipment
from esb.models.reservation import RESERVATION_STATUS_ACTIVE, RESERVATION_TYPE_ADMIN_HOLD, Reservation
from esb.models.reservation_series import ReservationOccurrenceException, ReservationSeries
from esb.models.user import User
from esb.services import notification_service, reservation_policy
from esb.services.reservation_occurrences import list_series_for_scope, load_excluded_dates
from esb.services.reservation_read_service import list_reservable_equipment
from esb.services.reservation_recurrence import (
    ScheduledOccurrence,
    first_self_overlap,
    first_series_overlap,
    iter_occurrences,
    series_window,
)
from esb.services.reservation_service import (
    get_reservation_equipment, lock_reservation_equipment, validate_admin_reservation_request,
)
from esb.utils.exceptions import ValidationError
from esb.utils.logging import log_mutation
from esb.utils.timezones import utc_now_naive


@dataclass(frozen=True, slots=True)
class ConcreteSeriesConflict:
    reservation_id: int
    equipment_id: int
    equipment_name: str
    original_local_date: date
    starts_at: datetime
    ends_at: datetime
    conditional: bool


@dataclass(frozen=True, slots=True)
class SeriesPairConflict:
    other_series_id: int
    other_series_summary: str
    equipment_id: int | None
    equipment_name: str | None
    candidate_occurrence: ScheduledOccurrence
    other_occurrence: ScheduledOccurrence
    conditional: bool


@dataclass(frozen=True, slots=True)
class SeriesPolicyWarning:
    violation: reservation_policy.ReservationViolation
    equipment_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ReservationSeriesPreview:
    summary: str
    samples: tuple[ScheduledOccurrence, ...]
    covered_equipment: tuple[Equipment, ...]
    hard_errors: tuple[reservation_policy.ReservationViolation, ...]
    warnings: tuple[SeriesPolicyWarning, ...]
    concrete_conflicts: tuple[ConcreteSeriesConflict, ...]
    series_conflicts: tuple[SeriesPairConflict, ...]


def find_concrete_conflicts(
    series: ReservationSeries, *, skipped_dates: Collection[date] = (), for_update: bool = False,
) -> tuple[ConcreteSeriesConflict, ...]:
    """Check every active concrete booking in the shared scope and lifetime."""
    starts_at, ends_at = series_window(series)
    query = (
        db.select(Reservation)
        .options(joinedload(Reservation.equipment).joinedload(Equipment.reservation_settings))
        .where(
            Reservation.status == RESERVATION_STATUS_ACTIVE,
            Reservation.starts_at < ends_at,
            Reservation.ends_at > starts_at,
        )
    )
    if not series.all_equipment:
        query = query.where(Reservation.equipment_id == series.equipment_id)
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    conflicts = []
    for booking in db.session.scalars(query):
        for occurrence in iter_occurrences(
            series, booking.starts_at, booking.ends_at, excluded_dates=skipped_dates,
        ):
            conflicts.append(ConcreteSeriesConflict(
                booking.id, booking.equipment_id, booking.equipment.name, occurrence.original_local_date,
                booking.starts_at, booking.ends_at,
                conditional=bool(reservation_policy.collect_equipment_violations(booking.equipment)),
            ))
    return tuple(sorted(conflicts, key=lambda item: (item.original_local_date, item.equipment_id, item.reservation_id)))


def find_series_conflicts(
    series: ReservationSeries,
    *,
    skipped_dates: Collection[date] = (),
    now: datetime | None = None,
    for_update: bool = False,
) -> tuple[SeriesPairConflict, ...]:
    """Check existing series in matching scopes over the next six months, using one exception query."""
    now = utc_now_naive() if now is None else now
    candidates = [
        other for other in list_series_for_scope(series.equipment_id, for_update=for_update) if other.id != series.id
    ]
    excluded = load_excluded_dates({other.id for other in candidates}, for_update=for_update)
    conflicts = []
    for other in candidates:
        overlap = first_series_overlap(
            series, other, now=now, first_excluded=skipped_dates, second_excluded=excluded.get(other.id, ()),
        )
        if overlap is None:
            continue
        equipment_id = series.equipment_id if series.equipment_id is not None else other.equipment_id
        equipment = (
            get_reservation_equipment(equipment_id, for_update=for_update) if equipment_id is not None else None
        )
        conflicts.append(SeriesPairConflict(
            other.id, series_summary(other), equipment_id, equipment.name if equipment is not None else None,
            *overlap, conditional=bool(equipment and reservation_policy.collect_equipment_violations(equipment)),
        ))
    return tuple(conflicts)


def preview_admin_reservation_series(
    series: ReservationSeries,
    *,
    actor_user_id: int,
    skipped_dates: Collection[date] = (),
    now: datetime | None = None,
    for_update: bool = False,
) -> ReservationSeriesPreview:
    """Review a proposed series and optional date skips without persisting them."""
    with db.session.no_autoflush:
        require_series_admin(actor_user_id)
        return _preview_series(series, skipped_dates, now, for_update=for_update)


def _preview_series(
    series: ReservationSeries, skipped_dates: Collection[date], now: datetime | None, *, for_update: bool,
) -> ReservationSeriesPreview:
    now = utc_now_naive() if now is None else now
    if now.tzinfo is not None:
        raise ValidationError("Series preview requires a UTC-naive current time.")
    validate_admin_reservation_request(
        owner_user_id=series.user_id, notes=series.notes, reservation_type=series.reservation_type,
    )
    if series.all_equipment:
        if series.equipment_id is not None or series.reservation_type != RESERVATION_TYPE_ADMIN_HOLD:
            raise ValidationError("All equipment is available for ownerless admin holds only.")
        equipment = tuple(sorted(list_reservable_equipment(for_update=for_update), key=lambda item: item.id))
    else:
        if series.equipment_id is None:
            raise ValidationError("Select equipment for the reservation series.")
        equipment = (get_reservation_equipment(series.equipment_id, for_update=for_update),)
    return _preview_schedule(series, equipment, frozenset(skipped_dates), now, for_update=for_update)


def require_series_admin(actor_user_id: int) -> User:
    actor = db.session.get(User, actor_user_id, populate_existing=True)
    if actor is None or not actor.is_active or actor.role not in reservation_policy.RESERVATION_POLICY_OVERRIDE_ROLES:
        raise ValidationError("Admin reservations require a staff or technician actor")
    return actor


def _preview_schedule(
    series: ReservationSeries, equipment: tuple[Equipment, ...], skipped_dates: frozenset[date], now: datetime,
    *, for_update: bool,
) -> ReservationSeriesPreview:
    hard_errors = []
    warnings = defaultdict(list)
    samples = ()
    try:
        starts_at, ends_at = series_window(series)
        samples = tuple(islice(iter_occurrences(series, starts_at, ends_at, excluded_dates=skipped_dates), 8))
        if not samples:
            hard_errors.append(reservation_policy.ReservationViolation(
                "empty_series", "The series must include at least one bookable occurrence.",
            ))
        elif first_self_overlap(series) is not None:
            hard_errors.append(reservation_policy.ReservationViolation(
                "series_self_overlap", "The series overlaps one of its own occurrences.",
            ))
    except ValidationError as error:
        hard_errors.append(reservation_policy.ReservationViolation("invalid_series_schedule", str(error)))

    if samples:
        # Policies depend on local time of day and duration, which every occurrence shares, so the first
        # occurrence stands in for the rule. Revisit this if a policy ever depends on the weekday or date.
        first = samples[0].starts_at
        for item in equipment:
            settings = item.reservation_settings
            exceeds_advance = settings is not None and _exceeds_advance_window(
                series, skipped_dates, now, ends_at, settings.max_advance_notice_minutes,
            )
            for violation in reservation_policy.collect_schedule_violations(
                item, first, series.duration_minutes, now, exceeds_maximum_advance=exceeds_advance,
            ):
                if violation.overridable:
                    warnings[violation].append(item.id)
                elif violation not in hard_errors:
                    hard_errors.append(violation)
        if not equipment and first < now:
            hard_errors.append(reservation_policy.ReservationViolation(
                reservation_policy.VIOLATION_START_IN_PAST, "Reservation cannot start in the past",
            ))

    return ReservationSeriesPreview(
        summary=series_summary(series),
        samples=samples,
        covered_equipment=equipment,
        hard_errors=tuple(hard_errors),
        warnings=tuple(SeriesPolicyWarning(warning, tuple(ids)) for warning, ids in warnings.items()),
        concrete_conflicts=() if hard_errors else find_concrete_conflicts(
            series, skipped_dates=skipped_dates, for_update=for_update,
        ),
        series_conflicts=() if hard_errors else find_series_conflicts(
            series, skipped_dates=skipped_dates, now=now, for_update=for_update,
        ),
    )


def _exceeds_advance_window(
    series: ReservationSeries, skipped_dates: Collection[date], now: datetime, ends_at: datetime, minutes: int,
) -> bool:
    if series.ends_on is None and series.cutoff_on is None:
        return True
    notice = timedelta(minutes=minutes)
    if notice >= ends_at - now:
        return False
    latest_allowed = now + notice
    return any(
        occurrence.starts_at > latest_allowed
        for occurrence in iter_occurrences(series, latest_allowed, ends_at, excluded_dates=skipped_dates)
    )


def series_summary(series: ReservationSeries) -> str:
    anchor = series.starts_on
    if series.pattern == "weekly":
        repeats = f"Weekly on {anchor:%A}"
    elif series.pattern == "monthly_by_date":
        repeats = f"Monthly on day {anchor.day}"
    elif series.pattern == "monthly_by_weekday":
        ordinal = ("first", "second", "third", "fourth", "fifth")[(anchor.day - 1) // 7]
        repeats = f"Monthly on the {ordinal} {anchor:%A}"
    else:
        return "Invalid repeat pattern"
    if series.cutoff_on is not None:
        return f"{repeats} at {series.start_time:%H:%M}, with future occurrences canceled from {series.cutoff_on}"
    end = f"through {series.ends_on.isoformat()}" if series.ends_on is not None else "until canceled"
    return f"{repeats} at {series.start_time:%H:%M} {end}"


def series_review_fingerprint(preview: ReservationSeriesPreview) -> str:
    """Bind exactly the warnings, coverage and overlap identities shown in review."""
    reviewed = (
        tuple(item.id for item in preview.covered_equipment), preview.hard_errors,
        preview.warnings, preview.concrete_conflicts, preview.series_conflicts,
    )
    return sha256(json.dumps(reviewed, default=str).encode()).hexdigest()


class SeriesReviewChanged(ValidationError):
    """The signed review no longer matches current scheduling state."""


def confirm_reservation_series(
    series: ReservationSeries,
    *,
    actor_user_id: int,
    reviewed_fingerprint: str,
    skipped_dates: set[date],
    approved_dates: set[date],
    approved_series_ids: set[int],
    acknowledge_warnings: bool,
    now: datetime | None = None,
) -> ReservationSeries:
    """Commit a reviewed series and decisions with the equipment locks held."""
    try:
        actor = require_series_admin(actor_user_id)
        lock_reservation_equipment(None if series.all_equipment else {series.equipment_id})
        saved = db.session.scalar(
            db.select(ReservationSeries).where(ReservationSeries.confirmation_key == series.confirmation_key)
            .with_for_update().execution_options(populate_existing=True)
        )
        if saved is not None:
            fields = (
                "equipment_id", "all_equipment", "user_id", "reservation_type", "notes",
                "starts_on", "start_time", "duration_minutes", "pattern", "ends_on",
            )
            if saved.created_by_user_id != actor_user_id or any(
                getattr(saved, field) != getattr(series, field) for field in fields
            ):
                raise ValidationError("Reservation confirmation is already in use.")
            db.session.commit()
            return saved

        now = utc_now_naive() if now is None else now
        review = _preview_series(series, (), now, for_update=True)
        if series_review_fingerprint(review) != reviewed_fingerprint:
            raise SeriesReviewChanged("Coverage or conflicts changed. Review the updated schedule.")
        if review.hard_errors:
            raise ValidationError(review.hard_errors[0].message)
        dates = {conflict.original_local_date for conflict in review.concrete_conflicts}
        if skipped_dates & approved_dates or skipped_dates | approved_dates != dates:
            raise ValidationError("Choose Skip or Approve for each conflicting date.")
        if not approved_series_ids <= {conflict.other_series_id for conflict in review.series_conflicts}:
            raise ValidationError("Standing approvals must match the reviewed series.")
        if skipped_dates:
            review = _preview_schedule(series, review.covered_equipment, frozenset(skipped_dates), now, for_update=True)
            if review.hard_errors:
                raise ValidationError(review.hard_errors[0].message)
        if not {conflict.other_series_id for conflict in review.series_conflicts} <= approved_series_ids:
            raise ValidationError("Approve each standing overlap that remains after skips.")
        if review.warnings and not acknowledge_warnings:
            raise ValidationError("Acknowledge the reservation policy warnings.")

        series.created_by_user_id = actor_user_id
        series.overridden_policy_codes = sorted({warning.violation.code for warning in review.warnings})
        db.session.add(series)
        db.session.flush()
        db.session.add_all([
            ReservationOccurrenceException(
                series_id=series.id, original_local_date=day, kind="skipped", actor_user_id=actor_user_id,
            )
            for day in sorted(skipped_dates)
        ])
        notification_service.queue_member_series_notification(series, "reservation_series_created", review.summary)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    notification_service.queue_static_reservation_refresh("reservation_series_created")
    log_mutation("reservation_series.created", actor.username, {
        "series_id": series.id, "equipment_id": series.equipment_id, "all_equipment": series.all_equipment,
        "skipped_dates": [day.isoformat() for day in sorted(skipped_dates)],
        "policy_codes": series.overridden_policy_codes,
        "approved_series_ids": [item.other_series_id for item in review.series_conflicts],
        "approved_reservation_ids": [item.reservation_id for item in review.concrete_conflicts],
    })
    return series
