"""Tests for series storage and the additive reservation migration."""

from datetime import date, datetime, time, timedelta
from uuid import uuid4

import pytest
from flask_migrate import downgrade, upgrade
from sqlalchemy import inspect
from sqlalchemy.exc import DBAPIError, IntegrityError

from esb import create_app
from esb.extensions import db
from esb.models import (
    Area,
    Equipment,
    Reservation,
    ReservationOccurrenceException,
    ReservationSeries,
    User,
)
from tests.reservation_helpers import create_reservation_row


def _series(equipment, actor, **overrides):
    values = {
        "equipment_id": equipment.id,
        "user_id": actor.id,
        "created_by_user_id": actor.id,
        "notes": "Weekly class",
        "starts_on": date(2027, 6, 1),
        "start_time": time(18),
        "duration_minutes": 60,
        "pattern": "weekly",
        "confirmation_key": str(uuid4()),
    }
    return ReservationSeries(**(values | overrides))


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"user_id": None}, "type_owner"),
        ({"reservation_type": "admin_hold"}, "type_owner"),
        ({"reservation_type": "unknown"}, "type_owner"),
        ({"equipment_id": None, "reservation_type": "admin_hold", "user_id": None}, "equipment_scope"),
        ({"all_equipment": True, "equipment_id": None}, "equipment_scope"),
        ({"all_equipment": True, "reservation_type": "admin_hold", "user_id": None}, "equipment_scope"),
        ({"notes": "   "}, "notes"),
        ({"duration_minutes": 0}, "duration"),
        ({"pattern": "daily"}, "pattern"),
        ({"ends_on": date(2027, 5, 31)}, "end"),
        ({"cutoff_on": date(2027, 6, 1)}, "cutoff"),
        ({"truncated_at": datetime(2027, 5, 31)}, "cutoff"),
        (
            {"cutoff_on": date(2027, 5, 31), "truncated_at": datetime(2027, 5, 30)},
            "cutoff",
        ),
        (
            {
                "ends_on": date(2027, 6, 8),
                "cutoff_on": date(2027, 6, 15),
                "truncated_at": datetime(2027, 6, 7),
            },
            "cutoff",
        ),
    ],
)
def test_series_constraints(make_equipment, staff_user, overrides, constraint):
    db.session.add(_series(make_equipment(), staff_user, **overrides))

    with pytest.raises(DBAPIError, match=f"ck_reservation_series_{constraint}"):
        db.session.flush()
    db.session.rollback()


def test_occurrence_exception_constraints(make_equipment, staff_user):
    equipment = make_equipment()
    first_booking = create_reservation_row(equipment, staff_user, starts_at=datetime(2027, 6, 1, 22))
    second_booking = create_reservation_row(equipment, staff_user, starts_at=datetime(2027, 6, 1, 22, 30))
    first = _series(equipment, staff_user)
    second = _series(equipment, staff_user)
    db.session.add_all([first, second])
    db.session.flush()
    occurrence = {"series_id": first.id, "original_local_date": first.starts_on}
    db.session.add_all([
        ReservationOccurrenceException(**occurrence, kind="canceled", actor=staff_user),
        ReservationOccurrenceException(
            series=first,
            original_local_date=date(2027, 6, 8),
            kind="replaced",
            replacement_reservation=first_booking,
            actor=staff_user,
        ),
    ])
    db.session.commit()

    invalid_records = [
        ReservationOccurrenceException(**occurrence, kind="skipped"),
        ReservationOccurrenceException(series_id=first.id, original_local_date=date(2027, 6, 15), kind="replaced"),
        ReservationOccurrenceException(
            series_id=first.id,
            original_local_date=date(2027, 6, 15),
            kind="canceled",
            replacement_reservation_id=second_booking.id,
        ),
        ReservationOccurrenceException(
            series_id=first.id,
            original_local_date=date(2027, 6, 15),
            kind="replaced",
            replacement_reservation_id=first_booking.id,
        ),
    ]
    for record in invalid_records:
        with pytest.raises(DBAPIError), db.session.begin_nested():
            db.session.add(record)
            db.session.flush()


def test_series_migration_preserves_existing_reservations(monkeypatch):
    # Alembic's logging config disables loggers used by later tests.
    monkeypatch.setattr("logging.config.fileConfig", lambda *args, **kwargs: None)
    with create_app("testing").app_context():
        previous_revision = "f6a7b8c9d0e1"
        upgrade(revision=previous_revision)

        equipment = Equipment(
            name="Laser",
            manufacturer="TestCo",
            model="Model X",
            area=Area(name="Woodshop", slack_channel="#woodshop"),
        )
        actor = User(username="staff", email="staff@example.com", password_hash="unused", role="staff")
        db.session.add_all([equipment, actor])
        db.session.flush()
        starts_at = datetime(2027, 6, 1, 22)
        reservation_fields = {
            "equipment_id": equipment.id,
            "starts_at": starts_at,
            "ends_at": starts_at + timedelta(hours=1),
        }
        original = Reservation(
            **reservation_fields,
            user=actor,
            created_via="admin",
            created_by_user=actor,
            notes="Class booking",
            status="canceled",
            canceled_at=starts_at - timedelta(days=1),
            canceled_by_user=actor,
        )
        replacement = Reservation(
            **reservation_fields, user=actor, created_via="admin", replaces_reservation=original
        )
        slack = Reservation(
            **reservation_fields, created_via="slack", slack_user_id="U123", slack_display_name="Slack Member"
        )
        db.session.add_all([original, replacement, slack])
        db.session.commit()
        reservations = db.select(Reservation.__table__).order_by(Reservation.id)
        before = db.session.execute(reservations).all()
        db.session.remove()

        upgrade()

        assert db.session.execute(reservations).all() == before
        assert ["equipment_id"] in [
            index["column_names"] for index in inspect(db.engine).get_indexes("reservation_series")
        ]
        equipment = db.session.get(Equipment, before[0].equipment_id)
        actor = db.session.get(User, before[0].user_id)
        hold = _series(
            equipment,
            actor,
            reservation_type="admin_hold",
            user_id=None,
            equipment_id=None,
            all_equipment=True,
        )
        course = _series(
            equipment,
            actor,
            ends_on=date(2027, 6, 8),
            cutoff_on=date(2027, 6, 8),
            truncated_at=datetime(2027, 6, 2),
            truncated_by_user_id=actor.id,
        )
        db.session.add_all([hold, course])
        db.session.commit()

        assert hold.ends_on is None
        assert hold.all_equipment is True
        assert hold.equipment is None
        assert course.all_equipment is False
        assert course.equipment == equipment
        assert course.ends_on == course.cutoff_on == date(2027, 6, 8)
        assert course.start_time == time(18)
        assert course.user == course.created_by_user == course.truncated_by_user == actor
        assert course.overridden_policy_codes == []
        course_id, hold_id = course.id, hold.id

        db.session.add(_series(equipment, actor, confirmation_key=course.confirmation_key))
        with pytest.raises(IntegrityError, match="uq_reservation_series_confirmation_key|confirmation_key"):
            db.session.flush()
        db.session.rollback()

        db.session.add(_series(equipment, actor, all_equipment=True, equipment_id=None))
        with pytest.raises(DBAPIError, match="ck_reservation_series_equipment_scope"):
            db.session.flush()
        db.session.rollback()
        db.session.remove()

        course = db.session.get(ReservationSeries, course_id)
        course.previous_cutoffs = [{"day": "2027-06-08", "at": "2027-06-01T12:00:00", "actor": "Staff"}]
        db.session.add(ReservationOccurrenceException(
            series_id=hold_id, original_local_date=date(2027, 6, 1), kind="skipped"
        ))
        db.session.commit()
        db.session.remove()
        assert db.session.get(ReservationSeries, course_id).previous_cutoffs[0]["day"] == "2027-06-08"
        db.session.remove()

        with pytest.raises(SystemExit) as error:
            downgrade(revision=previous_revision)
        assert error.value.code == 1
        assert db.session.scalar(db.select(db.func.count()).select_from(ReservationSeries)) == 2
        db.session.execute(db.delete(ReservationOccurrenceException))
        db.session.execute(db.delete(ReservationSeries))
        db.session.commit()
        db.session.remove()
        downgrade(revision=previous_revision)
        assert not inspect(db.engine).has_table("reservation_series")
        assert not inspect(db.engine).has_table("reservation_occurrence_exceptions")
        assert db.session.execute(reservations).all() == before
