"""Public and administrative reservation read models."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import islice
from typing import TypedDict

from sqlalchemy import and_, or_
from sqlalchemy.orm import joinedload

from esb.extensions import db
from esb.models.area import Area
from esb.models.equipment import Equipment
from esb.models.equipment_reservation_settings import EquipmentReservationSettings
from esb.models.reservation import (
    RESERVATION_CREATED_VIA,
    RESERVATION_STATUSES,
    RESERVATION_STATUS_ACTIVE,
    RESERVATION_STATUS_CANCELED,
    Reservation,
)
from esb.models.reservation_series import ReservationOccurrenceException, ReservationSeries
from esb.models.user import User
from esb.services.reservation_occurrences import (
    GeneratedReservation, get_generated_reservation, list_effective_reservations, load_excluded_dates,
)
from esb.services.reservation_recurrence import ScheduledOccurrence, iter_occurrences, scheduled_occurrence_on
from esb.utils.exceptions import ValidationError
from esb.utils.reservation_refs import (
    ReservationReference, SeriesOccurrenceRef, format_reservation_reference, parse_reservation_reference,
)
from esb.utils.timezones import (
    local_date_range_to_utc,
    to_utc_naive,
    utc_naive_to_local,
    utc_now_naive,
)

ACTIVE_STATUS = RESERVATION_STATUS_ACTIVE
CANCELED_STATUS = RESERVATION_STATUS_CANCELED
ADMIN_RESERVATION_DEFAULT_HISTORY_DAYS = 14
# Public pages show admin-placed and recurring bookings beyond the member booking window.
PUBLIC_CALENDAR_DISPLAY_WINDOW = timedelta(days=90)
ADMIN_RESERVATION_MAX_HISTORY_DAYS = 90
ADMIN_RESERVATION_PAGE_SIZE = 25


def _utc_now() -> datetime:
    """Compatibility seam for deterministic read-model tests."""
    return utc_now_naive()


class AdminReservationRow(TypedDict):
    id: int | str
    equipment_id: int | None
    equipment: str
    area: str
    equipment_archived: bool
    reservations_disabled: bool
    user: str
    reservation_type: str
    starts_at: str
    ends_at: str
    starts_at_label: str
    ends_at_label: str
    status: str
    created_via: str
    created_by: str
    canceled_by: str
    replaces_reservation_id: int | None
    replaces_label: str
    replaced_by_reservation_id: int | None
    replaced_by_label: str
    override_codes: list[str]
    note: str
    calendar_label: str
    occurrence_reference: str | None
    cutoff_reference: str | None
    can_edit: bool


class AdminPagination(TypedDict):
    page: int
    pages: int
    total: int
    has_prev: bool
    has_next: bool


class AdminCalendarData(TypedDict):
    startDate: str
    startsOn: str
    endsOn: str
    columns: list[dict]
    events: list[dict]
    details: dict[str, AdminReservationRow]
    reservations: list[AdminReservationRow]
    pagination: AdminPagination


@dataclass(frozen=True)
class AdminReservationFilters:
    """Validated filters for the admin reservation calendar and history list."""

    starts_on: date
    ends_on: date
    calendar_date: date
    area_id: int | None = None
    equipment_id: int | None = None
    user_id: int | None = None
    status: str | None = None
    created_via: str | None = None

    def query_params(self) -> dict[str, str | int]:
        """Return non-empty query parameters needed to reproduce this view."""
        values: dict[str, str | int] = {
            "starts_on": self.starts_on.isoformat(),
            "ends_on": self.ends_on.isoformat(),
            "calendar_date": self.calendar_date.isoformat(),
        }
        for name in ("area_id", "equipment_id", "user_id", "status", "created_via"):
            value = getattr(self, name)
            if value is not None:
                values[name] = value
        return values


def list_reservable_equipment(*, for_update: bool = False) -> list[Equipment]:
    """Return non-archived equipment with enabled reservation settings."""
    query = (
        db.select(Equipment)
            .join(EquipmentReservationSettings)
            .options(joinedload(Equipment.reservation_settings))
            .filter(
                Equipment.is_archived.is_(False),
                EquipmentReservationSettings.reservations_enabled.is_(True),
            )
            .order_by(Equipment.name)
    )
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    return list(db.session.scalars(query))


def _public_display_window(settings: EquipmentReservationSettings) -> timedelta:
    """Show bookings at least this far ahead, even past the member booking window."""
    return max(PUBLIC_CALENDAR_DISPLAY_WINDOW, timedelta(minutes=settings.max_advance_notice_minutes))


def get_admin_reservation_creation_options() -> dict[str, list]:
    """Return equipment and active members eligible for admin creation."""
    return {
        "equipment": list_reservable_equipment(),
        "users": list(
            db.session.execute(db.select(User).filter(User.is_active.is_(True)).order_by(User.username)).scalars().all()
        ),
    }


def get_user_reservation(
    reservation_id: ReservationReference,
    user_id: int | None,
    slack_user_id: str | None = None,
) -> Reservation | GeneratedReservation | None:
    """Return a reservation only when either supplied identity owns it.

    Series occurrences belong to ESB accounts only and must not have ended.
    """
    if isinstance(reservation_id, SeriesOccurrenceRef):
        try:
            book = get_generated_reservation(reservation_id)
        except ValidationError:
            return None
        return book if user_id is not None and book.user_id == user_id and book.ends_at > _utc_now() else None
    owner_filters = _owner_filters(user_id, slack_user_id)
    if not owner_filters:
        return None
    return db.session.execute(
        db.select(Reservation).filter(Reservation.id == reservation_id, or_(*owner_filters))
    ).scalar_one_or_none()


@dataclass(frozen=True)
class UserReservationPage:
    reservations: list[Reservation | GeneratedReservation]
    previous: str | None = None
    next: str | None = None


def _page_key(starts_at: datetime, reference: ReservationReference) -> tuple[datetime, bool, int]:
    generated = isinstance(reference, SeriesOccurrenceRef)
    return starts_at, generated, reference.series_id if generated else reference


def list_user_reservation_page(
    user_id: int | None, slack_user_id: str | None, *, cursor: str | None = None, page_size: int = 12,
) -> UserReservationPage:
    """Page upcoming bookings by UTC start and booking identity."""
    owners = _owner_filters(user_id, slack_user_id)
    if not owners:
        return UserReservationPage([])
    backwards = False
    boundary = None
    if cursor:
        try:
            direction, start, reference = cursor.split("|", 2)
            starts_at = datetime.fromisoformat(start)
            if direction not in ("next", "previous") or starts_at.tzinfo is not None:
                raise ValueError
            backwards = direction == "previous"
            boundary = _page_key(starts_at, parse_reservation_reference(reference))
        except (ValueError, ValidationError) as error:
            raise ValidationError("Invalid reservation page.") from error

    now = _utc_now()
    query = db.select(Reservation).options(joinedload(Reservation.equipment)).where(
        or_(*owners), Reservation.status == ACTIVE_STATUS, Reservation.ends_at > now,
    )
    if boundary:
        start, generated, id_value = boundary
        same_start = Reservation.starts_at == start
        if backwards:
            tie = same_start if generated else and_(same_start, Reservation.id < id_value)
            query = query.where(or_(Reservation.starts_at < start, tie))
        else:
            tie = False if generated else and_(same_start, Reservation.id > id_value)
            query = query.where(or_(Reservation.starts_at > start, tie))
    order = (
        (Reservation.starts_at.desc(), Reservation.id.desc()) if backwards
        else (Reservation.starts_at, Reservation.id)
    )
    entries = [
        (_page_key(book.starts_at, book.id), book)
        for book in db.session.scalars(query.order_by(*order).limit(page_size + 1))
    ]
    if user_id is not None:
        rules = list(db.session.scalars(
            db.select(ReservationSeries).where(ReservationSeries.user_id == user_id)
            .options(joinedload(ReservationSeries.equipment))
        ))
        excluded = load_excluded_dates({rule.id for rule in rules})
        first, end = now, datetime.max
        if boundary:
            if backwards:
                end = boundary[0] + min(timedelta(microseconds=1), datetime.max - boundary[0])
            else:
                first = max(now, boundary[0])
        for rule in rules:
            eligible = (
                (key, GeneratedReservation(rule, occurrence))
                for occurrence in iter_occurrences(
                    rule, first, end, excluded_dates=excluded.get(rule.id, ()), reverse=backwards,
                )
                if (key := (occurrence.starts_at, True, rule.id))
                and (boundary is None or (key < boundary if backwards else key > boundary))
            )
            entries.extend(islice(eligible, page_size + 1))
    entries.sort(key=lambda item: item[0], reverse=backwards)
    has_more = len(entries) > page_size
    books = [book for _, book in entries[:page_size]]
    if backwards:
        books.reverse()
    if not books:
        return UserReservationPage([])

    def make_cursor(direction, book):
        return f"{direction}|{book.starts_at.isoformat()}|{book.id}"

    return UserReservationPage(
        books,
        previous=make_cursor("previous", books[0]) if (has_more if backwards else cursor) else None,
        next=make_cursor("next", books[-1]) if (cursor if backwards else has_more) else None,
    )


def _owner_filters(user_id: int | None, slack_user_id: str | None) -> list:
    filters = []
    if user_id is not None:
        filters.append(Reservation.user_id == user_id)
    if slack_user_id:
        filters.append(Reservation.slack_user_id == slack_user_id)
    return filters


def get_admin_reservation(reservation_id: int) -> Reservation:
    """Return a reservation and its edit/display relationships for admin actions."""
    reservation = db.session.execute(
        db.select(Reservation)
        .options(
            joinedload(Reservation.equipment),
            joinedload(Reservation.user),
        )
        .filter(Reservation.id == reservation_id)
    ).scalar_one_or_none()
    if reservation is None:
        raise ValidationError(f"Reservation with id {reservation_id} not found")
    return reservation


def get_public_availability(now=None) -> dict:
    """Build a privacy-safe reservation availability read model."""
    now_utc = to_utc_naive(now) if now is not None else _utc_now()
    equipment_items = []

    for equipment in list_reservable_equipment():
        settings = equipment.reservation_settings
        window_end = now_utc + _public_display_window(settings)
        reservations = list_effective_reservations(
            equipment,
            now_utc,
            window_end,
        )
        equipment_items.append(
            {
                "id": equipment.id,
                "name": equipment.name,
                "reservation_slug": settings.reservation_slug,
                "reservations_enabled": settings.reservations_enabled,
                "min_advance_notice_minutes": settings.min_advance_notice_minutes,
                "max_advance_notice_minutes": settings.max_advance_notice_minutes,
                "min_duration_minutes": settings.min_duration_minutes,
                "max_duration_minutes": settings.max_duration_minutes,
                "slot_granularity_minutes": settings.slot_granularity_minutes,
                "reservations": [
                    {
                        "label": "Reserved",
                        "starts_at": reservation.starts_at.replace(tzinfo=UTC).isoformat(),
                        "ends_at": reservation.ends_at.replace(tzinfo=UTC).isoformat(),
                    }
                    for reservation in reservations
                ],
            }
        )

    return {
        "equipment": equipment_items,
    }


def get_public_calendar_data(now=None) -> dict:
    """Build privacy-safe public reservation calendar data."""
    now_utc = to_utc_naive(now) if now is not None else _utc_now()
    local_now = utc_naive_to_local(now_utc)

    columns = []
    events = []
    for equipment in list_reservable_equipment():
        settings = equipment.reservation_settings
        window_end = now_utc + _public_display_window(settings)
        reservations = list_effective_reservations(
            equipment,
            now_utc,
            window_end,
        )
        resource_id = str(equipment.id)
        columns.append(
            {
                "id": resource_id,
                "name": equipment.name,
            }
        )
        for reservation in reservations:
            starts_at = utc_naive_to_local(reservation.starts_at).replace(tzinfo=None)
            ends_at = utc_naive_to_local(reservation.ends_at).replace(tzinfo=None)
            events.append(
                {
                    "id": (
                        str(reservation.reference) if isinstance(reservation.reference, int)
                        # Opaque on purpose: the public page must not reveal that a booking recurs.
                        else f"occurrence-{len(events)}"
                    ),
                    "resource": resource_id,
                    "start": starts_at.isoformat(timespec="seconds"),
                    "end": ends_at.isoformat(timespec="seconds"),
                    "text": "Reserved",
                    "backColor": "#2f6f73",
                    "barColor": "#164e52",
                    "fontColor": "#ffffff",
                }
            )

    return {
        "startDate": local_now.date().isoformat(),
        "columns": columns,
        "events": events,
    }


def parse_admin_reservation_filters(
    args,
    *,
    now: datetime | None = None,
) -> tuple[AdminReservationFilters, tuple[str, ...]]:
    """Parse request arguments into bounded, typed admin reservation filters."""
    now_utc = to_utc_naive(now) if now is not None else _utc_now()
    today = utc_naive_to_local(now_utc).date()
    default_start = today - timedelta(days=ADMIN_RESERVATION_DEFAULT_HISTORY_DAYS)
    default_end = today + timedelta(days=ADMIN_RESERVATION_DEFAULT_HISTORY_DAYS)
    warnings = []

    starts_on = _parse_admin_filter_date(args.get("starts_on"), default_start, "start", warnings)
    ends_on = _parse_admin_filter_date(args.get("ends_on"), default_end, "end", warnings)
    if ends_on < starts_on:
        warnings.append("Reservation end date must be on or after the start date; using the default range.")
        starts_on, ends_on = default_start, default_end
    elif (ends_on - starts_on).days > ADMIN_RESERVATION_MAX_HISTORY_DAYS:
        warnings.append(
            f"Reservation date range is limited to {ADMIN_RESERVATION_MAX_HISTORY_DAYS} days; using the default range."
        )
        starts_on, ends_on = default_start, default_end

    calendar_date = _parse_admin_filter_date(args.get("calendar_date"), today, "calendar", warnings)
    status = _parse_admin_choice(args.get("status"), RESERVATION_STATUSES, "status", warnings)
    created_via = _parse_admin_choice(args.get("created_via"), RESERVATION_CREATED_VIA, "source", warnings)

    filters = AdminReservationFilters(
        starts_on=starts_on,
        ends_on=ends_on,
        calendar_date=calendar_date,
        area_id=_parse_admin_filter_id(args.get("area_id"), "area", warnings),
        equipment_id=_parse_admin_filter_id(args.get("equipment_id"), "equipment", warnings),
        user_id=_parse_admin_filter_id(args.get("user_id"), "user", warnings),
        status=status,
        created_via=created_via,
    )
    return _validate_admin_filter_ids(filters, warnings), tuple(warnings)


def get_admin_reservation_filter_options() -> dict[str, list]:
    """Return all historical filter choices, including archived objects."""
    return {
        "areas": list(db.session.execute(db.select(Area).order_by(Area.sort_order, Area.name)).scalars().all()),
        "equipment": list(
            db.session.execute(
                db.select(Equipment).options(joinedload(Equipment.reservation_settings)).order_by(Equipment.name)
            )
            .scalars()
            .all()
        ),
        "users": list(db.session.execute(db.select(User).order_by(User.username)).scalars().all()),
    }


def get_admin_calendar_data(
    *,
    filters: AdminReservationFilters,
    page: int = 1,
    per_page: int = ADMIN_RESERVATION_PAGE_SIZE,
) -> AdminCalendarData:
    """Build private calendar data and a paginated administrative history list."""
    history_equipment = _admin_filtered_equipment(filters)
    history_equipment_ids = [equipment.id for equipment in history_equipment]
    # History must retain reservations made before equipment was archived or
    # reservations were disabled. The default calendar, however, should only
    # show tools that can currently be reserved. An explicit equipment filter
    # is an investigation workflow, so it continues to show that one tool.
    calendar_equipment = [
        equipment
        for equipment in history_equipment
        if filters.equipment_id is not None
        or (
            not equipment.is_archived
            and equipment.reservation_settings is not None
            and equipment.reservation_settings.reservations_enabled
        )
    ]
    calendar_equipment_ids = [equipment.id for equipment in calendar_equipment]

    list_query = _admin_reservation_query(
        filters,
        history_equipment_ids,
        filters.starts_on,
        filters.ends_on,
    )
    series = list(db.session.scalars(db.select(ReservationSeries).options(
        joinedload(ReservationSeries.user), joinedload(ReservationSeries.created_by_user),
        joinedload(ReservationSeries.truncated_by_user),
    )))
    by_series = {}
    by_replacement = {}
    if series:
        first_date = min(filters.starts_on, filters.calendar_date)
        last_date = max(filters.ends_on, filters.calendar_date)
        window_start, window_end = local_date_range_to_utc(first_date, last_date)
        lookback = 1 + max(rule.duration_minutes for rule in series) // 1440
        first_original = date.fromordinal(max(date.min.toordinal(), first_date.toordinal() - lookback))
        exception = ReservationOccurrenceException
        exceptions = db.session.scalars(
            db.select(exception).options(joinedload(exception.actor))
            .outerjoin(Reservation, Reservation.id == exception.replacement_reservation_id)
            .where(or_(
                exception.original_local_date.between(first_original, last_date),
                and_(Reservation.starts_at < window_end, Reservation.ends_at > window_start),
            ))
        )
        for exception in exceptions:
            by_series.setdefault(exception.series_id, {})[exception.original_local_date] = exception
            if exception.replacement_reservation_id is not None:
                by_replacement[exception.replacement_reservation_id] = exception
    list_reservations = list(db.session.scalars(list_query))
    list_generated = _admin_series_entries(
        series, by_series, history_equipment, filters, filters.starts_on, filters.ends_on,
    )
    history = sorted(
        [(book.starts_at, _serialize_admin_reservation(book)) for book in list_reservations] + list_generated,
        key=lambda item: (item[0], (isinstance(item[1]["id"], int), item[1]["id"])), reverse=True,
    )
    total = len(history)
    pages = (total + per_page - 1) // per_page
    page = min(max(page, 1), pages) if pages else 1
    list_rows = [row for _, row in history[(page - 1) * per_page:page * per_page]]

    calendar_start, calendar_end = local_date_range_to_utc(filters.calendar_date, filters.calendar_date)
    calendar_reservations = []
    if calendar_equipment_ids:
        if filters.starts_on <= filters.calendar_date <= filters.ends_on:
            calendar_reservations = sorted(
                (book for book in list_reservations if book.equipment_id in calendar_equipment_ids
                 and book.starts_at < calendar_end and book.ends_at > calendar_start),
                key=lambda book: (book.starts_at, book.id),
            )
        else:
            calendar_reservations = list(db.session.scalars(_admin_reservation_query(
                filters, calendar_equipment_ids, filters.calendar_date, filters.calendar_date,
            ).order_by(Reservation.starts_at, Reservation.id)))
    calendar_rows = [_serialize_admin_reservation(reservation) for reservation in calendar_reservations]
    calendar_rows.extend(row for _, row in _admin_series_entries(
        series, by_series, calendar_equipment, filters, filters.calendar_date, filters.calendar_date, calendar=True,
    ))
    displayed_ids = {row["id"] for row in calendar_rows + list_rows if isinstance(row["id"], int)}
    if displayed_ids:
        replacement_links = dict(
            db.session.execute(
                db.select(Reservation.replaces_reservation_id, Reservation.id).filter(
                    Reservation.replaces_reservation_id.in_(displayed_ids)
                )
            ).all()
        )
        for row in calendar_rows + list_rows:
            replacement_id = replacement_links.get(row["id"])
            if replacement_id is not None:
                row["replaced_by_reservation_id"] = replacement_id
                row["replaced_by_label"] = f"Reservation #{replacement_id}"
            exception = by_replacement.get(row["id"])
            if exception is not None:
                series_label = f"Series occurrence on {exception.original_local_date}"
                row["replaces_label"] = " · ".join(filter(None, (row["replaces_label"], series_label)))
                if row["status"] == ACTIVE_STATUS:
                    row["cutoff_reference"] = format_reservation_reference(
                        SeriesOccurrenceRef(exception.series_id, exception.original_local_date),
                    )
    details = {str(row["id"]): row for row in calendar_rows + list_rows}
    events = []
    for row in calendar_rows:
        if row["equipment_id"] is not None:
            events.append(_serialize_admin_calendar_event(row))
        else:
            for item in calendar_equipment:
                if not _equipment_reservable(item):
                    continue
                event = _serialize_admin_calendar_event(row)
                event.update(id=f"{row['id']}:{item.id}", resource=str(item.id), detailId=str(row["id"]))
                events.append(event)

    return {
        "startDate": filters.calendar_date.isoformat(),
        "startsOn": filters.starts_on.isoformat(),
        "endsOn": filters.ends_on.isoformat(),
        "columns": [_serialize_admin_equipment(equipment) for equipment in calendar_equipment],
        "events": events,
        "details": details,
        "reservations": list_rows,
        "pagination": {
            "page": page,
            "pages": pages,
            "total": total,
            "has_prev": page > 1,
            "has_next": page < pages,
        },
    }


def _equipment_reservable(equipment: Equipment) -> bool:
    return bool(
        not equipment.is_archived and equipment.reservation_settings
        and equipment.reservation_settings.reservations_enabled
    )


def _admin_series_entries(series, by_series, equipment, filters, starts_on, ends_on, *, calendar=False):
    if filters.created_via not in (None, "admin"):
        return []
    starts_at, ends_at = local_date_range_to_utc(starts_on, ends_on)
    items = {item.id: item for item in equipment}
    has_reservable = any(_equipment_reservable(item) for item in equipment)
    rows = []
    now = _utc_now()
    for rule in series:
        if filters.user_id is not None and filters.user_id != rule.user_id:
            continue
        if rule.all_equipment:
            if not has_reservable and (calendar or filters.area_id is not None or filters.equipment_id is not None):
                continue
        elif rule.equipment_id not in items:
            continue
        exceptions = by_series.get(rule.id, {})
        occurrences = {
            item.original_local_date: item for item in iter_occurrences(rule, starts_at, ends_at)
        }
        if not calendar or filters.status == CANCELED_STATUS:
            for day in exceptions.keys() - occurrences.keys():
                if day.toordinal() < starts_on.toordinal() - (1 + rule.duration_minutes // 1440) or day > ends_on:
                    continue
                occurrence = scheduled_occurrence_on(rule, day, include_cutoff=True)
                if occurrence is not None and occurrence.starts_at < ends_at and occurrence.ends_at > starts_at:
                    occurrences[day] = occurrence
        for day, occurrence in occurrences.items():
            exception = exceptions.get(day)
            status = CANCELED_STATUS if exception is not None else ACTIVE_STATUS
            if filters.status is not None and filters.status != status:
                continue
            if calendar and exception is not None and filters.status != CANCELED_STATUS:
                continue
            book = GeneratedReservation(rule, occurrence, exception)
            row = _serialize_admin_reservation(book)
            row["can_edit"] = status == ACTIVE_STATUS and not rule.all_equipment and book.starts_at > now
            if status == ACTIVE_STATUS and book.starts_at > now:
                row["cutoff_reference"] = book.id
            rows.append((book.starts_at, row))
        if calendar or filters.status == ACTIVE_STATUS or rule.truncated_at is None:
            continue
        cutoffs = [*(rule.previous_cutoffs or ()), {
            "day": rule.cutoff_on.isoformat(), "at": rule.truncated_at.isoformat(),
            "actor": rule.truncated_by_user.display_name if rule.truncated_by_user else "",
        }]
        for cutoff in cutoffs:
            at = datetime.fromisoformat(cutoff["at"])
            if not starts_at <= at < ends_at:
                continue
            audit = GeneratedReservation(rule, ScheduledOccurrence(date.fromisoformat(cutoff["day"]), at, at))
            row = _serialize_admin_reservation(audit)
            row.update(
                id=f"cutoff:{rule.id}:{cutoff['day']}", status=CANCELED_STATUS, occurrence_reference=None, can_edit=False,
                note=f"Canceled future occurrences from {cutoff['day']}. {rule.notes}",
                canceled_by=cutoff["actor"],
            )
            rows.append((at, row))
    return rows


def _parse_admin_filter_date(value, default: date, label: str, warnings: list[str]) -> date:
    if not value:
        return default
    try:
        return date.fromisoformat(value)
    except ValueError:
        warnings.append(f"Ignoring invalid reservation {label} date filter.")
        return default


def _parse_admin_filter_id(value, label: str, warnings: list[str]) -> int | None:
    if not value:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        warnings.append(f"Ignoring invalid reservation {label} filter.")
        return None
    if parsed <= 0:
        warnings.append(f"Ignoring invalid reservation {label} filter.")
        return None
    return parsed


def _parse_admin_choice(value, choices, label: str, warnings: list[str]) -> str | None:
    if not value:
        return None
    if value not in choices:
        warnings.append(f"Ignoring invalid reservation {label} filter.")
        return None
    return value


def _validate_admin_filter_ids(
    filters: AdminReservationFilters,
    warnings: list[str],
) -> AdminReservationFilters:
    values = {
        "area_id": filters.area_id,
        "equipment_id": filters.equipment_id,
        "user_id": filters.user_id,
    }
    models = {"area_id": Area, "equipment_id": Equipment, "user_id": User}
    for name, value in values.items():
        if value is not None and db.session.get(models[name], value) is None:
            warnings.append(f"Ignoring unknown reservation {name[:-3]} filter.")
            values[name] = None
    return AdminReservationFilters(
        starts_on=filters.starts_on,
        ends_on=filters.ends_on,
        calendar_date=filters.calendar_date,
        status=filters.status,
        created_via=filters.created_via,
        **values,
    )


def _admin_filtered_equipment(filters: AdminReservationFilters) -> list[Equipment]:
    query = db.select(Equipment).options(
        joinedload(Equipment.area),
        joinedload(Equipment.reservation_settings),
    )
    if filters.area_id is not None:
        query = query.filter(Equipment.area_id == filters.area_id)
    if filters.equipment_id is not None:
        query = query.filter(Equipment.id == filters.equipment_id)
    return list(db.session.execute(query.order_by(Equipment.name)).scalars().all())


def _admin_reservation_query(
    filters: AdminReservationFilters,
    equipment_ids: list[int],
    starts_on: date,
    ends_on: date,
):
    starts_at, ends_at = local_date_range_to_utc(starts_on, ends_on)
    query = (
        db.select(Reservation)
        .options(
            joinedload(Reservation.equipment).joinedload(Equipment.area),
            joinedload(Reservation.equipment).joinedload(Equipment.reservation_settings),
            joinedload(Reservation.user),
            joinedload(Reservation.created_by_user),
            joinedload(Reservation.canceled_by_user),
            joinedload(Reservation.replaces_reservation),
        )
        .filter(
            Reservation.equipment_id.in_(equipment_ids),
            Reservation.starts_at < ends_at,
            Reservation.ends_at > starts_at,
        )
    )
    if filters.user_id is not None:
        query = query.filter(Reservation.user_id == filters.user_id)
    if filters.status is not None:
        query = query.filter(Reservation.status == filters.status)
    if filters.created_via is not None:
        query = query.filter(Reservation.created_via == filters.created_via)
    return query


def _serialize_admin_equipment(equipment: Equipment) -> dict:
    settings = equipment.reservation_settings
    disabled = settings is None or not settings.reservations_enabled
    badges = []
    if equipment.is_archived:
        badges.append("Archived")
    if disabled:
        badges.append("Reservations disabled")
    return {
        "id": str(equipment.id),
        "name": equipment.name,
        "badges": badges,
    }


def _serialize_admin_calendar_event(row: AdminReservationRow) -> dict:
    return {
        "id": str(row["id"]),
        "resource": str(row["equipment_id"]),
        "start": row["starts_at"],
        "end": row["ends_at"],
        "text": row["calendar_label"],
        "backColor": "#4f5d75" if row["status"] == CANCELED_STATUS else "#2f6f73",
        "barColor": "#2d3142" if row["status"] == CANCELED_STATUS else "#164e52",
        "fontColor": "#ffffff",
    }


def _serialize_admin_reservation(reservation: Reservation | GeneratedReservation) -> AdminReservationRow:
    starts_local = utc_naive_to_local(reservation.starts_at)
    ends_local = utc_naive_to_local(reservation.ends_at)
    equipment = reservation.equipment
    settings = equipment.reservation_settings if equipment else None
    owner = reservation.owner_display_name
    equipment_name = equipment.name if equipment else "All equipment"
    note = reservation.notes or ""
    calendar_label = f"{equipment_name}: {owner}"
    if note:
        calendar_label = f"{calendar_label} - {note}"
    return {
        "id": reservation.id,
        "equipment_id": reservation.equipment_id,
        "equipment": equipment_name,
        "area": equipment.area.name if equipment and equipment.area else "",
        "equipment_archived": bool(equipment and equipment.is_archived),
        "reservations_disabled": equipment is not None and (settings is None or not settings.reservations_enabled),
        "user": owner,
        "reservation_type": reservation.reservation_type,
        "starts_at": starts_local.replace(tzinfo=None).isoformat(timespec="seconds"),
        "ends_at": ends_local.replace(tzinfo=None).isoformat(timespec="seconds"),
        "starts_at_label": _format_local_datetime_label(starts_local),
        "ends_at_label": _format_local_datetime_label(ends_local),
        "status": reservation.status,
        "created_via": reservation.created_via,
        "created_by": (
            reservation.created_by_user.display_name
            if reservation.created_by_user
            else owner if reservation.created_via == "slack" else ""
        ),
        "canceled_by": (
            reservation.canceled_by_user.display_name
            if reservation.canceled_by_user
            else owner if reservation.status == CANCELED_STATUS and reservation.is_slack_owned else ""
        ),
        "replaces_reservation_id": reservation.replaces_reservation_id,
        "replaces_label": (
            f"Reservation #{reservation.replaces_reservation_id}" if reservation.replaces_reservation_id else ""
        ),
        "replaced_by_reservation_id": None,
        "replaced_by_label": reservation.replaced_by_label if isinstance(reservation, GeneratedReservation) else "",
        "override_codes": reservation.overridden_policy_codes or [],
        "note": note,
        "calendar_label": calendar_label,
        "occurrence_reference": reservation.id if isinstance(reservation, GeneratedReservation) else None,
        "cutoff_reference": None,
        "can_edit": reservation.status == ACTIVE_STATUS,
    }


def _format_local_datetime_label(value: datetime) -> str:
    return f"{value.strftime('%Y-%m-%d')} {value.strftime('%I:%M %p').lstrip('0')}"
