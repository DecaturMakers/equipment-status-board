from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import event

from esb.extensions import db
from esb.models import PendingNotification, ReservationOccurrenceException, ReservationSeries
from esb.services import equipment_service, notification_service, reservation_policy
from esb.services import reservation_read_service, reservation_service
from esb.services import reservation_series_actions as actions
from esb.services import reservation_series_service as series_service
from esb.services.reservation_occurrences import list_effective_reservations
from esb.services.reservation_series_service import (
    find_concrete_conflicts,
    find_series_conflicts,
    preview_admin_reservation_series,
)
from esb.utils.exceptions import ValidationError
from esb.utils.reservation_refs import SeriesOccurrenceRef
from esb.utils.timezones import local_datetime_to_utc, to_utc_naive
from tests.reservation_helpers import (
    create_reservation_row,
    create_reservation_settings,
    freeze_reservation_now,
)


ANCHOR = date(2027, 6, 1)
NOW = datetime(2027, 6, 1, 12)


def _series(equipment=None, **overrides):
    values = {
        "equipment_id": equipment.id if equipment else None,
        "all_equipment": equipment is None,
        "reservation_type": "admin_hold",
        "notes": "Private maintenance details",
        "starts_on": ANCHOR,
        "start_time": time(18),
        "duration_minutes": 60,
        "pattern": "weekly",
        "confirmation_key": str(uuid4()),
    }
    return ReservationSeries(**(values | overrides))


def _store(*rows):
    db.session.add_all(rows)
    db.session.commit()


def test_effective_read_suppresses_originals_and_lists_actual_replacements_once(make_equipment, staff_user):
    tool = make_equipment()
    create_reservation_settings(tool)
    moved_in = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 10, 14))
    moved_out = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 17, 14))
    canceled = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 12, 14), status="canceled")
    ordinary = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 13, 14))
    series = _series(tool)
    _store(
        ReservationOccurrenceException(
            series=series, original_local_date=ANCHOR, kind="replaced", replacement_reservation=moved_in,
        ),
        ReservationOccurrenceException(series=series, original_local_date=date(2027, 6, 8), kind="skipped"),
        ReservationOccurrenceException(
            series=series, original_local_date=date(2027, 6, 15), kind="replaced", replacement_reservation=moved_out,
        ),
        ReservationOccurrenceException(
            series=series, original_local_date=date(2027, 6, 22), kind="replaced", replacement_reservation=canceled,
        ),
    )

    statements = []

    def record_query(_, __, statement, *args):
        statements.append(statement)

    engine = db.engine
    event.listen(engine, "before_cursor_execute", record_query)
    try:
        rows = list_effective_reservations(tool, datetime(2027, 6, 8), datetime(2027, 6, 25))
    finally:
        event.remove(engine, "before_cursor_execute", record_query)
    assert [row.reference for row in rows] == [moved_in.id, ordinary.id, moved_out.id]
    assert statements and all(statement.lstrip().startswith("SELECT") for statement in statements)

    narrow = list_effective_reservations(tool, datetime(2027, 6, 8), datetime(2027, 6, 16))
    assert [row.reference for row in narrow] == [moved_in.id, ordinary.id]


def test_all_equipment_hold_is_anonymous_and_applies_after_another_tool_is_enabled(
    make_area, make_equipment, staff_user, monkeypatch,
):
    freeze_reservation_now(monkeypatch, NOW)
    area = make_area()
    first_tool = make_equipment(area=area)
    later_tool = make_equipment(name="Later Tool", area=area)
    create_reservation_settings(first_tool)
    later_settings = create_reservation_settings(later_tool, slug="later", enabled=False)
    hold = _series()
    _store(hold)
    reference = SeriesOccurrenceRef(hold.id, ANCHOR)

    def evaluate(tool, hour):
        return reservation_service.evaluate_reservation_request(
            equipment_id=tool.id, starts_at_utc=datetime(2027, 6, 1, hour, tzinfo=UTC),
            duration_minutes=60, actor_user_id=staff_user.id, lock_equipment=True,
        )

    assert evaluate(later_tool, 22).hard_violations[0].code == reservation_policy.VIOLATION_RESERVATIONS_DISABLED
    later_settings.reservations_enabled = True
    db.session.commit()
    for tool in (first_tool, later_tool):
        conflicts = evaluate(tool, 22).violations
        assert [(item.code, item.conflicting_references) for item in conflicts] == [
            (reservation_policy.VIOLATION_CONFLICT, (reference,))
        ]
        assert evaluate(tool, 23).violations == ()

    available = reservation_read_service.get_public_availability(now=NOW.replace(tzinfo=UTC))
    assert {item["id"] for item in available["equipment"]} == {first_tool.id, later_tool.id}
    for item in available["equipment"]:
        assert item["reservations"][0] == {
            "label": "Reserved", "starts_at": "2027-06-01T22:00:00+00:00", "ends_at": "2027-06-01T23:00:00+00:00",
        }
    calendar = reservation_read_service.get_public_calendar_data(now=NOW.replace(tzinfo=UTC))
    assert {item["resource"] for item in calendar["events"]} == {str(first_tool.id), str(later_tool.id)}
    assert len({item["id"] for item in calendar["events"]}) == len(calendar["events"])
    assert "series:" not in str(calendar) and hold.notes not in str(calendar)


def test_one_time_booking_checks_first_and_last_minutes_and_distant_availability(
    make_equipment, staff_user, monkeypatch,
):
    freeze_reservation_now(monkeypatch, NOW)
    tool = make_equipment()
    create_reservation_settings(tool)
    series = _series(tool)
    _store(series)
    for hour, minute, expected in [(21, 59, False), (22, 0, True), (22, 59, True), (23, 0, False)]:
        result = reservation_service.evaluate_reservation_request(
            equipment_id=tool.id, starts_at_utc=datetime(2027, 6, 1, hour, minute, tzinfo=UTC),
            duration_minutes=1, actor_user_id=staff_user.id,
        )
        assert any(item.code == reservation_policy.VIOLATION_CONFLICT for item in result.violations) is expected

    distant_date = ANCHOR + timedelta(weeks=105)
    distant_start = local_datetime_to_utc(distant_date, time(18))
    with pytest.raises(ValidationError, match="overlaps an existing reservation"):
        reservation_service.create_reservation(
            equipment_id=tool.id, owner_user_id=staff_user.id, starts_at_utc=distant_start,
            duration_minutes=60, notes=None, created_via="slack", actor_user_id=staff_user.id,
        )
    excluded = reservation_service.evaluate_reservation_request(
        equipment_id=tool.id, starts_at_utc=distant_start, duration_minutes=60,
        actor_user_id=staff_user.id, exclude_occurrence=SeriesOccurrenceRef(series.id, distant_date),
    )
    assert all(item.code != reservation_policy.VIOLATION_CONFLICT for item in excluded.violations)


def test_concrete_conflicts_cover_dormant_items_and_distant_active_bookings(make_area, make_equipment, staff_user):
    area = make_area()
    tool = make_equipment(area=area)
    dormant = make_equipment(name="Dormant", area=area)
    create_reservation_settings(tool)
    create_reservation_settings(dormant, slug="dormant", enabled=False)
    crosses_start = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 1, 21, 45))
    same_date = create_reservation_row(dormant, staff_user, starts_at=datetime(2027, 6, 1, 22))
    distant_date = ANCHOR + timedelta(weeks=400)
    distant = create_reservation_row(
        tool, staff_user, starts_at=to_utc_naive(local_datetime_to_utc(distant_date, time(18))),
    )
    create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 1, 22), status="canceled")

    conflicts = find_concrete_conflicts(_series())
    assert [(item.original_local_date, item.reservation_id, item.conditional) for item in conflicts] == [
        (ANCHOR, crosses_start.id, False), (ANCHOR, same_date.id, True), (distant_date, distant.id, False),
    ]
    assert [item.reservation_id for item in find_concrete_conflicts(_series(tool, ends_on=ANCHOR))] == [crosses_start.id]
    assert [item.reservation_id for item in find_concrete_conflicts(_series(), skipped_dates={ANCHOR})] == [distant.id]


def test_pair_conflicts_respect_equipment_scope_and_suppressed_dates(make_area, make_equipment):
    area = make_area()
    first_tool = make_equipment(area=area)
    second_tool = make_equipment(name="Other Tool", area=area)
    create_reservation_settings(first_tool)
    create_reservation_settings(second_tool, slug="other", enabled=False)
    other = _series(second_tool)
    hold = _series()
    _store(other, ReservationOccurrenceException(series=hold, original_local_date=ANCHOR, kind="skipped"))

    mixed, = find_series_conflicts(_series(first_tool), now=NOW)
    assert mixed.other_series_id == hold.id
    assert mixed.equipment_id == first_tool.id
    assert mixed.other_occurrence.original_local_date == date(2027, 6, 8)

    dormant, global_pair = find_series_conflicts(_series(), now=NOW)
    assert dormant.other_series_id == other.id and dormant.conditional
    assert dormant.equipment_id == second_tool.id
    assert global_pair.other_series_id == hold.id and global_pair.equipment_id is None


def test_disjoint_open_series_load_rules_and_exceptions_once(make_equipment):
    tool = make_equipment()
    _store(_series(tool, starts_on=ANCHOR + timedelta(days=1)))
    statements = []

    def record_query(_, __, statement, *args):
        statements.append(statement)

    proposal = _series(tool)
    engine = db.engine
    event.listen(engine, "before_cursor_execute", record_query)
    try:
        assert find_series_conflicts(proposal, now=NOW) == ()
    finally:
        event.remove(engine, "before_cursor_execute", record_query)
    assert len(statements) == 2


def test_admin_preview_groups_warnings_and_recalculates_whole_scope_skip(make_area, make_equipment, tech_user):
    area = make_area()
    first_tool = make_equipment(area=area)
    second_tool = make_equipment(name="Other Tool", area=area)
    create_reservation_settings(first_tool)
    create_reservation_settings(second_tool, slug="other")
    conflict_a = create_reservation_row(first_tool, tech_user, starts_at=datetime(2027, 6, 1, 22))
    conflict_b = create_reservation_row(second_tool, tech_user, starts_at=datetime(2027, 6, 1, 22))
    hold = _series()
    actor_id = tech_user.id
    db.session.add(hold)

    preview = preview_admin_reservation_series(hold, actor_user_id=actor_id, now=NOW)
    assert hold.id is None and hold in db.session.new
    db.session.expunge(hold)
    assert preview.summary == "Weekly on Tuesday at 18:00 until canceled"
    assert preview.hard_errors == ()
    assert len(preview.samples) == 8
    assert [item.reservation_id for item in preview.concrete_conflicts] == [conflict_a.id, conflict_b.id]
    warning, = preview.warnings
    assert warning.violation.code == reservation_policy.VIOLATION_MAX_ADVANCE_NOTICE
    assert warning.equipment_ids == (first_tool.id, second_tool.id)

    skipped = preview_admin_reservation_series(hold, actor_user_id=tech_user.id, now=NOW, skipped_dates={ANCHOR})
    assert skipped.samples[0].original_local_date == date(2027, 6, 8)
    assert skipped.concrete_conflicts == ()
    assert db.session.scalar(db.select(db.func.count()).select_from(ReservationSeries)) == 0
    assert db.session.scalar(db.select(db.func.count()).select_from(ReservationOccurrenceException)) == 0

    hold.ends_on = ANCHOR
    empty = preview_admin_reservation_series(hold, actor_user_id=tech_user.id, now=NOW, skipped_dates={ANCHOR})
    assert [error.code for error in empty.hard_errors] == ["empty_series"]


def test_admin_preview_checks_actual_final_included_date_and_hard_failures(make_equipment, staff_user):
    tool = make_equipment()
    settings = create_reservation_settings(tool, max_advance=7 * 24 * 60)
    hold = _series(tool, ends_on=date(2027, 6, 9))
    late = preview_admin_reservation_series(hold, actor_user_id=staff_user.id, now=NOW)
    assert [warning.violation.code for warning in late.warnings] == [reservation_policy.VIOLATION_MAX_ADVANCE_NOTICE]
    skipped = preview_admin_reservation_series(
        hold, actor_user_id=staff_user.id, now=NOW, skipped_dates={date(2027, 6, 8)},
    )
    assert skipped.warnings == ()
    assert skipped.hard_errors == ()

    settings.reservations_enabled = False
    db.session.commit()
    disabled = preview_admin_reservation_series(hold, actor_user_id=staff_user.id, now=NOW)
    assert [error.code for error in disabled.hard_errors] == [reservation_policy.VIOLATION_RESERVATIONS_DISABLED]

    staff_user.role = "member"
    db.session.commit()
    with pytest.raises(ValidationError, match="staff or technician"):
        preview_admin_reservation_series(hold, actor_user_id=staff_user.id, now=NOW)


def _confirm(series, actor_id, *, reviewed=None, skipped=(), approved=(), pairs=(), warnings=True):
    if reviewed is None:
        preview = preview_admin_reservation_series(series, actor_user_id=actor_id, now=NOW)
        reviewed = series_service.series_review_fingerprint(preview)
    return series_service.confirm_reservation_series(
        series, actor_user_id=actor_id, now=NOW, reviewed_fingerprint=reviewed,
        skipped_dates=set(skipped), approved_dates=set(approved), approved_series_ids=set(pairs),
        acknowledge_warnings=warnings,
    )


def test_confirmation_rechecks_conflict_identity_and_rolls_back_on_failure(
    make_equipment, staff_user, monkeypatch,
):
    tool = make_equipment()
    create_reservation_settings(tool)
    old = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 1, 22))
    series = _series(tool, ends_on=ANCHOR)
    preview = preview_admin_reservation_series(series, actor_user_id=staff_user.id, now=NOW)
    reviewed = series_service.series_review_fingerprint(preview)
    old.status = "canceled"
    create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 1, 22))

    with pytest.raises(series_service.SeriesReviewChanged):
        _confirm(series, staff_user.id, reviewed=reviewed, approved={ANCHOR})
    with pytest.raises(ValidationError, match="Choose Skip or Approve"):
        _confirm(series, staff_user.id)

    def fail(*args):
        raise RuntimeError("queue failed")

    with monkeypatch.context() as patch:
        patch.setattr(notification_service, "queue_member_series_notification", fail)
        with pytest.raises(RuntimeError, match="queue failed"):
            _confirm(series, staff_user.id, approved={ANCHOR})
    assert db.session.scalar(db.select(db.func.count()).select_from(ReservationSeries)) == 0
    assert db.session.scalar(db.select(db.func.count()).select_from(PendingNotification)) == 0


def test_series_replay_queues_one_member_summary_and_one_refresh(app, make_equipment, staff_user, tech_user):
    app.config.update(SLACK_BOT_TOKEN="test", STATIC_PAGE_PUSH_TARGET="unused")
    tool = make_equipment()
    create_reservation_settings(tool)
    series = _series(tool, reservation_type="member", user_id=tech_user.id)
    with pytest.raises(ValidationError, match="Acknowledge"):
        _confirm(series, staff_user.id, warnings=False)
    saved = _confirm(series, staff_user.id)
    replay = _series(tool, reservation_type="member", user_id=tech_user.id, confirmation_key=saved.confirmation_key)
    assert _confirm(replay, staff_user.id).id == saved.id
    notifications = list(db.session.scalars(db.select(PendingNotification).order_by(PendingNotification.id)))
    assert [item.notification_type for item in notifications] == ["slack_dm", "static_page_push"]
    message, _ = notification_service._format_slack_message(notifications[0].payload)
    assert "Weekly on Tuesday" in message and "until canceled" in message
    assert notifications[0].payload["recipient_email"] == tech_user.email

    reference = SeriesOccurrenceRef(saved.id, date(2027, 6, 8))
    review = actions.preview_series_cutoff(reference, actor_user_id=staff_user.id, now=NOW)
    assert review.count is None
    for _ in range(2):
        actions.truncate_reservation_series(
            reference, actor_user_id=staff_user.id, now=NOW, reviewed_fingerprint=review.fingerprint,
        )
    summaries = list(db.session.scalars(db.select(PendingNotification).where(
        PendingNotification.notification_type == "slack_dm",
    ).order_by(PendingNotification.id)))
    assert [item.payload["event_type"] for item in summaries] == [
        "reservation_series_created", "reservation_series_truncated",
    ]
    assert "2027-06-08" in notification_service._format_slack_message(summaries[-1].payload)[0]


def test_cutoff_uses_original_dates_and_preserves_in_progress_replacements(make_equipment, staff_user):
    tool = make_equipment()
    create_reservation_settings(tool)
    late_move = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 24, 22))
    early_move = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 17, 22))
    in_progress = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 6, 10, 11, 30))
    series = _series(tool, ends_on=date(2027, 7, 6))
    _store(*[
        ReservationOccurrenceException(
            series=series, original_local_date=day, kind="replaced", replacement_reservation=booking,
        ) for day, booking in [
            (date(2027, 6, 8), late_move), (date(2027, 6, 29), early_move), (date(2027, 7, 6), in_progress),
        ]
    ])
    now = datetime(2027, 6, 10, 12)
    with pytest.raises(ValidationError, match="active future occurrence"):
        actions.preview_series_cutoff(
            SeriesOccurrenceRef(series.id, date(2027, 7, 6)), actor_user_id=staff_user.id, now=now,
        )
    reference = SeriesOccurrenceRef(series.id, date(2027, 6, 22))
    review = actions.preview_series_cutoff(reference, actor_user_id=staff_user.id, now=now)
    assert review.count == 2
    with pytest.raises(series_service.SeriesReviewChanged):
        actions.truncate_reservation_series(reference, actor_user_id=staff_user.id, reviewed_fingerprint="stale", now=now)
    actions.truncate_reservation_series(
        reference, actor_user_id=staff_user.id, reviewed_fingerprint=review.fingerprint, now=now,
    )
    assert early_move.status == "canceled"
    assert late_move.status == in_progress.status == "active"
    assert series.cutoff_on == date(2027, 6, 22)


def test_second_cutoff_preserves_past_occurrences_without_restoring_canceled_dates(make_equipment, staff_user):
    tool = make_equipment()
    create_reservation_settings(tool)
    moved = create_reservation_row(tool, staff_user, starts_at=datetime(2027, 7, 7, 22))
    series = _series(tool)
    _store(ReservationOccurrenceException(
        series=series, original_local_date=date(2027, 6, 15), kind="replaced", replacement_reservation=moved,
    ))
    for day, now in [(date(2027, 6, 29), NOW), (date(2027, 6, 15), datetime(2027, 6, 30, 12))]:
        ref = SeriesOccurrenceRef(series.id, day)
        review = actions.preview_series_cutoff(ref, actor_user_id=staff_user.id, now=now)
        actions.truncate_reservation_series(
            ref, actor_user_id=staff_user.id, reviewed_fingerprint=review.fingerprint, now=now,
        )
    rows = list_effective_reservations(tool, datetime(2027, 6, 21), datetime(2027, 7, 9))
    assert [row.reference for row in rows] == [SeriesOccurrenceRef(series.id, date(2027, 6, 22))]
    assert moved.status == "canceled"
    assert series.previous_cutoffs[0]["day"] == "2027-06-29"


def test_slack_paging_preserves_tied_starts_and_checks_generated_ownership(
    make_equipment, staff_user, tech_user, monkeypatch,
):
    freeze_reservation_now(monkeypatch, NOW)
    tool = make_equipment()
    create_reservation_settings(tool)
    concrete = create_reservation_row(tool, tech_user, starts_at=datetime(2027, 6, 1, 22))
    first, second = (_series(tool, reservation_type="member", user_id=tech_user.id) for _ in range(2))
    _store(first, second)
    page = reservation_read_service.list_user_reservation_page(tech_user.id, "U1", page_size=2)
    assert [book.id for book in page.reservations] == [concrete.id, f"series:{first.id}:2027-06-01"]
    following = reservation_read_service.list_user_reservation_page(
        tech_user.id, "U1", page_size=2, cursor=page.next,
    )
    assert [book.id for book in following.reservations] == [
        f"series:{second.id}:2027-06-01", f"series:{first.id}:2027-06-08",
    ]
    assert reservation_read_service.list_user_reservation_page(
        tech_user.id, "U1", page_size=2, cursor=following.previous,
    ).reservations == page.reservations
    reference = SeriesOccurrenceRef(second.id, ANCHOR)
    assert reservation_read_service.get_user_reservation(reference, staff_user.id, "U2") is None
    with pytest.raises(ValidationError, match="no longer available"):
        actions.cancel_generated_reservation(reference, staff_user.id, require_owner=True, now=NOW)
    actions.cancel_generated_reservation(reference, tech_user.id, require_owner=True, now=NOW)
    assert reservation_read_service.get_user_reservation(reference, tech_user.id, "U1") is None


def test_move_rechecks_destination_and_keeps_replacement_chain_and_owner_notifications(
    app, make_area, make_equipment, staff_user, tech_user, monkeypatch,
):
    freeze_reservation_now(monkeypatch, NOW)
    monkeypatch.setattr(actions, "utc_now_naive", lambda: NOW)
    app.config["SLACK_BOT_TOKEN"] = "test"
    area = make_area()
    tool = make_equipment(area=area)
    destination = make_equipment(name="Destination", area=area)
    create_reservation_settings(tool)
    create_reservation_settings(destination, slug="destination")
    member_series = _series(tool, reservation_type="member", user_id=tech_user.id)
    standing = _series(destination)
    _store(member_series, standing)
    reference = SeriesOccurrenceRef(member_series.id, ANCHOR)
    command = {
        "equipment_id": destination.id, "owner_user_id": staff_user.id, "reservation_type": "member",
        "starts_at_utc": datetime(2027, 6, 1, 22, tzinfo=UTC), "duration_minutes": 60, "notes": "Moved for class",
    }
    preview = actions.preview_occurrence_move(reference, actor_user_id=staff_user.id, **command)
    violation, = preview.overridable_violations
    assert violation.conflicting_references == (SeriesOccurrenceRef(standing.id, ANCHOR),)
    with pytest.raises(series_service.SeriesReviewChanged):
        actions.move_generated_reservation(reference, actor_user_id=staff_user.id, reviewed_violations="stale", **command)
    moved = actions.move_generated_reservation(
        reference, actor_user_id=staff_user.id, reviewed_violations=actions.violation_fingerprint(
            preview.overridable_violations,
        ), **command,
    )
    messages = list(db.session.scalars(db.select(PendingNotification).order_by(PendingNotification.id)))
    assert [(message.payload["event_type"], message.target) for message in messages] == [
        ("reservation_canceled", tech_user.email), ("reservation_updated", staff_user.email),
    ]
    latest = reservation_service.replace_admin_reservation(
        reservation_id=moved.id, actor_user_id=staff_user.id,
        **(command | {"starts_at_utc": datetime(2027, 6, 2, 22, tzinfo=UTC)}),
    )
    assert latest.replaces_reservation_id == moved.id
    exception = db.session.get(ReservationOccurrenceException, (member_series.id, ANCHOR))
    assert exception.replacement_reservation_id == latest.id
    reservation_service.cancel_reservation(latest.id, staff_user.id)
    assert list_effective_reservations(tool, datetime(2027, 6, 1), datetime(2027, 6, 3)) == []
    with pytest.raises(ValidationError, match="no longer available"):
        actions.cancel_generated_reservation(reference, staff_user.id, now=NOW)


def _require_mariadb():
    if not getattr(db.engine.dialect, "is_mariadb", False):
        pytest.skip("Use MariaDB to exercise InnoDB row locks.")


@pytest.mark.parametrize("change", ["booking", "global", "eligibility"])
def test_mariadb_confirmation_sees_concurrent_commits(app, make_equipment, staff_user, monkeypatch, change):
    _require_mariadb()
    freeze_reservation_now(monkeypatch, NOW)
    tool = make_equipment()
    create_reservation_settings(tool, enabled=change != "eligibility")
    equipment_id, actor_id = tool.id, staff_user.id
    candidate = _series(tool if change == "booking" else None, ends_on=ANCHOR)
    reviewed = series_service.series_review_fingerprint(
        preview_admin_reservation_series(candidate, actor_user_id=actor_id, now=NOW)
    )
    competing_series = _series(ends_on=ANCHOR)
    reviewed_competitor = series_service.series_review_fingerprint(
        preview_admin_reservation_series(competing_series, actor_user_id=actor_id, now=NOW)
    )
    db.session.rollback()
    confirm_waiting = Event()
    engine = db.engine

    def saw_equipment_lock(connection, _, statement, *args):
        if connection.info.get("series_confirmation_test") and "FROM equipment" in statement and "FOR UPDATE" in statement:
            confirm_waiting.set()

    def confirm_in_other_transaction():
        with app.app_context():
            connection = db.session.connection()
            info = connection.info
            info["series_confirmation_test"] = True
            try:
                return _confirm(candidate, actor_id, reviewed=reviewed)
            finally:
                info.pop("series_confirmation_test", None)

    event.listen(engine, "before_cursor_execute", saw_equipment_lock)
    try:
        reservation_service.lock_reservation_equipment(None if change == "global" else {equipment_id})
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(confirm_in_other_transaction)
            try:
                assert confirm_waiting.wait(10)
                if change == "booking":
                    reservation_service.create_reservation(
                        equipment_id, actor_id, datetime(2027, 6, 1, 22, tzinfo=UTC), 60, "Concurrent", "slack",
                    )
                elif change == "global":
                    _confirm(competing_series, actor_id, reviewed=reviewed_competitor)
                else:
                    equipment_service.update_equipment_reservation_settings(
                        equipment_id=equipment_id, updated_by="staffuser", reservations_enabled=True,
                        reservation_slug="bookable-tool", min_advance_notice_minutes=0,
                        max_advance_notice_minutes=14 * 1440, min_duration_minutes=30,
                        max_duration_minutes=120, slot_granularity_minutes=30,
                    )
            finally:
                db.session.rollback()
            with pytest.raises(series_service.SeriesReviewChanged):
                future.result(timeout=15)
    finally:
        event.remove(engine, "before_cursor_execute", saw_equipment_lock)


def test_mariadb_opposing_equipment_moves_share_lock_order(app, make_area, make_equipment, staff_user, monkeypatch):
    _require_mariadb()
    freeze_reservation_now(monkeypatch, NOW)
    area = make_area()
    first = make_equipment(area=area)
    second = make_equipment(name="Second", area=area)
    create_reservation_settings(first)
    create_reservation_settings(second, slug="second")
    actor_id = staff_user.id
    first_book = create_reservation_row(first, staff_user, starts_at=datetime(2027, 6, 1, 17))
    second_book = create_reservation_row(second, staff_user, starts_at=datetime(2027, 6, 1, 18))
    moves = [(first_book.id, second.id, 19), (second_book.id, first.id, 20)]
    db.session.rollback()
    ready = Barrier(2)

    def move_in_transaction(move):
        reservation_id, equipment_id, hour = move
        with app.app_context():
            ready.wait(timeout=10)
            return reservation_service.replace_admin_reservation(
                reservation_id=reservation_id, equipment_id=equipment_id, owner_user_id=actor_id,
                starts_at_utc=datetime(2027, 6, 1, hour, tzinfo=UTC), duration_minutes=60,
                notes="Moved", actor_user_id=actor_id, reservation_type="member",
            ).equipment_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(move_in_transaction, move) for move in moves]
        assert [item.result(timeout=15) for item in futures] == [move[1] for move in moves]
