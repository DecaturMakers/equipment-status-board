"""Read concrete bookings and generated series occurrences as occupied intervals."""

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import or_

from esb.extensions import db
from esb.models.equipment import Equipment
from esb.models.reservation import RESERVATION_STATUS_ACTIVE, RESERVATION_STATUS_CANCELED, Reservation
from esb.models.reservation_series import ReservationOccurrenceException, ReservationSeries
from esb.services.reservation_recurrence import ScheduledOccurrence, iter_occurrences, scheduled_occurrence_on
from esb.utils.exceptions import ValidationError
from esb.utils.reservation_refs import ReservationReference, SeriesOccurrenceRef, format_reservation_reference


@dataclass(frozen=True, slots=True)
class EffectiveReservation:
    reference: ReservationReference
    starts_at: datetime
    ends_at: datetime


@dataclass(frozen=True, slots=True)
class GeneratedReservation:
    series: ReservationSeries
    occurrence: ScheduledOccurrence
    exception: ReservationOccurrenceException | None = None

    @property
    def reference(self):
        return SeriesOccurrenceRef(self.series.id, self.occurrence.original_local_date)

    @property
    def id(self):
        return format_reservation_reference(self.reference)

    @property
    def starts_at(self):
        return self.occurrence.starts_at

    @property
    def ends_at(self):
        return self.occurrence.ends_at

    @property
    def equipment(self):
        return self.series.equipment

    @property
    def equipment_id(self):
        return self.series.equipment_id

    @property
    def user(self):
        return self.series.user

    @property
    def user_id(self):
        return self.series.user_id

    @property
    def owner_display_name(self):
        return self.user.display_name if self.user else "Admin Hold"

    @property
    def reservation_type(self):
        return self.series.reservation_type

    @property
    def notes(self):
        return self.series.notes

    @property
    def status(self):
        return RESERVATION_STATUS_CANCELED if self.exception is not None else RESERVATION_STATUS_ACTIVE

    @property
    def created_by_user(self):
        return self.series.created_by_user

    @property
    def overridden_policy_codes(self):
        return self.series.overridden_policy_codes

    @property
    def canceled_by_user(self):
        return self.exception.actor if self.exception is not None else None

    @property
    def replaced_by_label(self):
        if self.exception is not None and self.exception.replacement_reservation_id is not None:
            return f"Reservation #{self.exception.replacement_reservation_id}"
        return ""

    is_slack_owned = False
    slack_user_id = None
    slack_display_name = None
    replaces_reservation_id = None
    created_via = "admin"


def get_series(series_id: int, *, for_update: bool = False) -> ReservationSeries:
    query = db.select(ReservationSeries).where(ReservationSeries.id == series_id)
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    series = db.session.scalar(query)
    if series is None:
        raise ValidationError("Reservation series not found.")
    return series


def get_occurrence_exception(reference: SeriesOccurrenceRef, *, for_update: bool = False):
    return db.session.get(
        ReservationOccurrenceException, (reference.series_id, reference.original_local_date),
        with_for_update=for_update, populate_existing=for_update,
    )


def get_generated_reservation(reference: SeriesOccurrenceRef, *, for_update: bool = False) -> GeneratedReservation:
    series = get_series(reference.series_id, for_update=for_update)
    occurrence = scheduled_occurrence_on(series, reference.original_local_date)
    if occurrence is None or get_occurrence_exception(reference, for_update=for_update) is not None:
        raise ValidationError("That occurrence is no longer available.")
    return GeneratedReservation(series, occurrence)


def list_series_for_scope(equipment_id: int | None, *, for_update: bool = False) -> list[ReservationSeries]:
    """Load rules with shared equipment scope. None selects all equipment."""
    query = db.select(ReservationSeries).order_by(ReservationSeries.id)
    if equipment_id is not None:
        query = query.where(or_(
            ReservationSeries.equipment_id == equipment_id, ReservationSeries.all_equipment.is_(True),
        ))
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    return list(db.session.execute(query).scalars())


def load_excluded_dates(
    series_ids: Collection[int],
    *,
    first_date: date | None = None,
    last_date: date | None = None,
    for_update: bool = False,
) -> dict[int, set[date]]:
    """Batch-load original dates suppressed by skips, cancellations, or moves."""
    dates = defaultdict(set)
    if not series_ids:
        return dates
    exception = ReservationOccurrenceException
    query = db.select(exception.series_id, exception.original_local_date).where(exception.series_id.in_(series_ids))
    if first_date is not None:
        query = query.where(exception.original_local_date >= first_date)
    if last_date is not None:
        query = query.where(exception.original_local_date <= last_date)
    if for_update:
        query = query.with_for_update()
    for series_id, original_local_date in db.session.execute(query):
        dates[series_id].add(original_local_date)
    return dates


def list_effective_reservations(
    equipment: Equipment,
    starts_at: datetime,
    ends_at: datetime,
    *,
    exclude_reservation_id: int | None = None,
    exclude_occurrence: SeriesOccurrenceRef | None = None,
    for_update: bool = False,
) -> list[EffectiveReservation]:
    """List active bookings overlapping a UTC-naive equipment window."""
    if starts_at >= ends_at:
        return []
    query = db.select(Reservation).where(
        Reservation.equipment_id == equipment.id,
        Reservation.status == RESERVATION_STATUS_ACTIVE,
        Reservation.starts_at < ends_at,
        Reservation.ends_at > starts_at,
    )
    if exclude_reservation_id is not None:
        query = query.where(Reservation.id != exclude_reservation_id)
    if for_update:
        # Revalidation must see rows committed after a MariaDB repeatable-read snapshot.
        query = query.with_for_update().execution_options(populate_existing=True)
    intervals = [
        EffectiveReservation(row.id, row.starts_at, row.ends_at)
        for row in db.session.execute(query).scalars()
    ]

    settings = equipment.reservation_settings
    if not equipment.is_archived and settings is not None and settings.reservations_enabled:
        generated = [
            (series, occurrence)
            for series in list_series_for_scope(equipment.id, for_update=for_update)
            for occurrence in iter_occurrences(series, starts_at, ends_at)
        ]
        if generated:
            dates = [occurrence.original_local_date for _, occurrence in generated]
            excluded = load_excluded_dates(
                {series.id for series, _ in generated}, first_date=min(dates), last_date=max(dates),
                for_update=for_update,
            )
            for series, occurrence in generated:
                reference = SeriesOccurrenceRef(series.id, occurrence.original_local_date)
                if reference == exclude_occurrence or occurrence.original_local_date in excluded.get(series.id, ()):
                    continue
                intervals.append(EffectiveReservation(reference, occurrence.starts_at, occurrence.ends_at))
    return sorted(intervals, key=lambda row: (row.starts_at, format_reservation_reference(row.reference)))
