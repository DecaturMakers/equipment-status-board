"""Transactional edits and cancellations for generated reservations."""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from itertools import islice

from esb.extensions import db
from esb.models.reservation import RESERVATION_STATUS_ACTIVE, RESERVATION_STATUS_CANCELED, Reservation
from esb.models.reservation_series import ReservationOccurrenceException
from esb.models.user import User
from esb.services import notification_service, reservation_policy, reservation_service
from esb.services.reservation_occurrences import (
    GeneratedReservation, get_generated_reservation, get_series,
)
from esb.services.reservation_recurrence import iter_occurrences, scheduled_occurrence_on, series_window
from esb.services.reservation_series_service import SeriesReviewChanged, require_series_admin, series_summary
from esb.utils.exceptions import ValidationError
from esb.utils.logging import log_mutation
from esb.utils.reservation_refs import SeriesOccurrenceRef
from esb.utils.timezones import utc_now_naive


def _lock_occurrence_equipment(reference: SeriesOccurrenceRef, equipment_id: int | None = None):
    series = get_series(reference.series_id)
    if series.all_equipment:
        reservation_service.lock_reservation_equipment()
    else:
        reservation_service.lock_reservation_equipment({series.equipment_id, equipment_id} - {None})


def _record_exception(book: GeneratedReservation, kind: str, actor: User, now: datetime, replacement=None):
    db.session.add(ReservationOccurrenceException(
        series_id=book.reference.series_id,
        original_local_date=book.reference.original_local_date,
        kind=kind, actor_user_id=actor.id, changed_at=now, replacement_reservation=replacement,
    ))


def _finish_action(event: str, actor: User, reference: SeriesOccurrenceRef, **data) -> None:
    notification_service.queue_static_reservation_refresh(event)
    log_mutation(f"reservation_series.{event}", actor.username, {
        "series_id": reference.series_id, "original_local_date": reference.original_local_date.isoformat(), **data,
    })


def cancel_generated_reservation(
    reference: SeriesOccurrenceRef, actor_user_id: int, *, require_owner: bool = False, now: datetime | None = None,
) -> GeneratedReservation:
    now = utc_now_naive() if now is None else now
    try:
        actor = db.session.get(User, actor_user_id) if require_owner else require_series_admin(actor_user_id)
        _lock_occurrence_equipment(reference)
        book = get_generated_reservation(reference, for_update=True)
        if require_owner and (actor is None or not actor.is_active or book.user_id != actor.id):
            raise ValidationError("That reservation is no longer available to cancel.")
        if book.ends_at <= now:
            raise ValidationError("Completed occurrences cannot be canceled.")
        _record_exception(book, "canceled", actor, now)
        if not require_owner:
            notification_service.queue_member_reservation_notification(book, "reservation_canceled", commit=False)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    _finish_action("occurrence_canceled", actor, reference)
    return book


def preview_occurrence_move(reference: SeriesOccurrenceRef | GeneratedReservation, *, actor_user_id: int, **command):
    actor = require_series_admin(actor_user_id)
    book = get_generated_reservation(reference) if isinstance(reference, SeriesOccurrenceRef) else reference
    return _evaluate_move(book, actor, command, for_update=False)


def _evaluate_move(book: GeneratedReservation, actor: User, command, *, for_update: bool):
    if book.series.all_equipment:
        raise ValidationError("Cancel and rebook to move an all-equipment occurrence.")
    if book.starts_at <= utc_now_naive():
        raise ValidationError("Only future occurrences can be moved.")
    reservation_service.validate_admin_reservation_request(
        owner_user_id=command["owner_user_id"], notes=command["notes"], reservation_type=command["reservation_type"],
    )
    return reservation_service.evaluate_reservation_request(
        equipment_id=command["equipment_id"], starts_at_utc=command["starts_at_utc"],
        duration_minutes=command["duration_minutes"], actor_user_id=actor.id,
        lock_equipment=for_update, exclude_occurrence=book.reference,
    )


def move_generated_reservation(reference: SeriesOccurrenceRef, *, actor_user_id: int, reviewed_violations, **command):
    try:
        actor = require_series_admin(actor_user_id)
        _lock_occurrence_equipment(reference, command["equipment_id"])
        book = get_generated_reservation(reference, for_update=True)
        result = _evaluate_move(book, actor, command, for_update=True)
        if result.hard_violations:
            raise ValidationError(result.hard_violations[0].message)
        if violation_fingerprint(result.overridable_violations) != reviewed_violations:
            raise SeriesReviewChanged("Conflicts changed. Review the occurrence move again.")
        reservation = reservation_service.persist_reservation(
            validated=result.validated, owner_user_id=command["owner_user_id"],
            notes=command["notes"], created_via="admin", reservation_type=command["reservation_type"],
            created_by_user_id=actor.id, overridden_policy_codes=[item.code for item in result.overridable_violations],
            commit=False,
        )
        _record_exception(book, "replaced", actor, utc_now_naive(), reservation)
        if book.user_id != reservation.user_id:
            notification_service.queue_member_reservation_notification(book, "reservation_canceled", commit=False)
        notification_service.queue_member_reservation_notification(reservation, "reservation_updated", commit=False)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    _finish_action("occurrence_moved", actor, reference, replacement_reservation_id=reservation.id)
    return reservation


def violation_fingerprint(violations: tuple[reservation_policy.ReservationViolation, ...]) -> str:
    return sha256(repr(violations).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class CutoffPreview:
    count: int | None
    examples: tuple[datetime, ...]
    fingerprint: str


def _cutoff_plan(series, reference, now, *, for_update=False):
    day = reference.original_local_date
    original = scheduled_occurrence_on(series, day)
    if original is None or (series.cutoff_on is not None and day >= series.cutoff_on):
        raise ValidationError("Choose an active future occurrence to cancel this and following.")

    query = db.select(ReservationOccurrenceException).where(
        ReservationOccurrenceException.series_id == series.id,
        ReservationOccurrenceException.original_local_date >= day,
    ).order_by(ReservationOccurrenceException.original_local_date)
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    exceptions = list(db.session.scalars(query))
    replacement_ids = {item.replacement_reservation_id for item in exceptions} - {None}
    replacements_query = db.select(Reservation).where(
        Reservation.id.in_(replacement_ids), Reservation.status == RESERVATION_STATUS_ACTIVE,
        Reservation.starts_at > now,
    ).order_by(Reservation.id)
    if for_update:
        replacements_query = replacements_query.with_for_update().execution_options(populate_existing=True)
    replacements = list(db.session.scalars(replacements_query)) if replacement_ids else []
    # The ordered exceptions include the selected day first if it was moved or canceled.
    if exceptions and exceptions[0].original_local_date == day:
        selected_is_future = any(row.id == exceptions[0].replacement_reservation_id for row in replacements)
    else:
        selected_is_future = original.starts_at > now
    if not selected_is_future:
        raise ValidationError("Choose an active future occurrence to cancel this and following.")

    excluded = {item.original_local_date for item in exceptions}
    _, ends_at = series_window(series)
    starts = (
        item.starts_at for item in iter_occurrences(series, max(original.starts_at, now), ends_at, excluded_dates=excluded)
        if item.original_local_date >= day and item.starts_at > now
    )
    examples = list(islice(starts, 5))
    count = None
    if series.ends_on is not None or series.cutoff_on is not None:
        count = len(examples) + sum(1 for _ in starts) + len(replacements)
    examples = tuple(sorted(examples + [item.starts_at for item in replacements])[:5])
    fingerprint = sha256(repr((
        reference, series.cutoff_on, count, examples,
        [(item.original_local_date, item.kind, item.replacement_reservation_id) for item in exceptions],
        [(item.id, item.starts_at, item.ends_at) for item in replacements],
    )).encode()).hexdigest()
    return CutoffPreview(count, examples, fingerprint), replacements


def preview_series_cutoff(reference: SeriesOccurrenceRef, *, actor_user_id: int, now: datetime | None = None):
    require_series_admin(actor_user_id)
    series = get_series(reference.series_id)
    now = utc_now_naive() if now is None else now
    return _cutoff_plan(series, reference, now)[0]


def truncate_reservation_series(
    reference: SeriesOccurrenceRef, *, actor_user_id: int, reviewed_fingerprint: str, now: datetime | None = None,
):
    now = utc_now_naive() if now is None else now
    try:
        actor = require_series_admin(actor_user_id)
        # An occurrence replacement may now live on any equipment.
        reservation_service.lock_reservation_equipment()
        series = get_series(reference.series_id, for_update=True)
        if series.cutoff_on == reference.original_local_date and series.truncated_by_user_id == actor.id:
            db.session.commit()
            return series
        review, replacements = _cutoff_plan(series, reference, now, for_update=True)
        if review.fingerprint != reviewed_fingerprint:
            raise SeriesReviewChanged("Affected occurrences changed. Review the cutoff again.")

        if series.cutoff_on is not None:
            series.previous_cutoffs = [*(series.previous_cutoffs or ()), {
                "day": series.cutoff_on.isoformat(), "at": series.truncated_at.isoformat(),
                "actor": series.truncated_by_user.display_name if series.truncated_by_user else "",
            }]
        series.cutoff_on = reference.original_local_date
        series.truncated_at = now
        series.truncated_by_user_id = actor.id
        for replacement in replacements:
            replacement.status = RESERVATION_STATUS_CANCELED
            replacement.canceled_at = now
            replacement.canceled_by_user_id = actor.id
        notification_service.queue_member_series_notification(
            series, "reservation_series_truncated", series_summary(series),
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    _finish_action("series_truncated", actor, reference, replacements=[row.id for row in replacements])
    return series
