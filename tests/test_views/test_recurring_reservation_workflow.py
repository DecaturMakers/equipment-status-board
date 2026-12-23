"""Exercise recurring bookings through the web, Slack and public calendar."""

import json
import re
from datetime import UTC, date, datetime
from unittest.mock import MagicMock

import pytest
from itsdangerous import TimestampSigner

from esb.extensions import db
from esb.models import ReservationOccurrenceException, ReservationSeries
from esb.services import reservation_series_actions, reservation_series_service, static_page_service
from esb.views.admin_reservations import _series_serializer
from tests.conftest import _create_user
from tests.reservation_helpers import create_reservation_row, create_reservation_settings, freeze_reservation_now
from tests.test_slack.test_handlers import _register_and_capture


NOW = datetime(2027, 6, 1, 12)


def _set_clock(monkeypatch):
    freeze_reservation_now(monkeypatch, NOW)
    for service in (reservation_series_actions, reservation_series_service):
        monkeypatch.setattr(service, "utc_now_naive", lambda: NOW)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(static_page_service, "datetime", Clock)


def _token(response):
    assert response.status_code == 200
    match = re.search(rb'name="confirmation_token"[^>]*value="([^"]+)"', response.data)
    assert match, response.get_data(as_text=True)
    return match.group(1).decode()


def _form(equipment_id, owner_id, **overrides):
    return {
        "equipment_id": equipment_id, "owner_user_id": owner_id,
        "reservation_type": "member", "start_date": "2027-06-01", "start_time": "18:00",
        "duration_minutes": "60", "notes": "Private recurring notes",
        "repeat_pattern": "weekly", "repeat_end": "through_date", "repeats_through": "2027-06-29",
    } | overrides


def test_weekly_series_workflow_across_admin_slack_history_and_static_calendar(
    app, staff_client, tech_user, make_area, make_equipment, monkeypatch,
):
    _set_clock(monkeypatch)
    area = make_area()
    tool = make_equipment(area=area)
    other = make_equipment(name="Other Tool", area=area)
    create_reservation_settings(tool, slug="tool", max_advance=40 * 1440)
    create_reservation_settings(other, slug="other", max_advance=40 * 1440)
    create_reservation_row(tool, tech_user, starts_at=datetime(2027, 6, 1, 22))
    create_reservation_row(tool, tech_user, starts_at=datetime(2027, 6, 8, 22))

    review = staff_client.post("/admin/reservations/new", data=_form(tool.id, tech_user.id))
    assert b"Review Reservation Series" in review.data
    data = {"confirmation_token": _token(review), "decision-2027-06-01": "skip", "decision-2027-06-08": "approve"}
    for _ in range(2):
        assert staff_client.post("/admin/reservations/series/confirm", data=data).status_code == 302
    series = db.session.scalars(db.select(ReservationSeries)).one()
    skipped = db.session.scalars(db.select(ReservationOccurrenceException)).one()
    assert (skipped.series_id, skipped.original_local_date, skipped.kind) == (series.id, date(2027, 6, 1), "skipped")

    move_path = f"/admin/reservations/occurrence/series:{series.id}:2027-06-15/edit"
    move = _form(other.id, tech_user.id, start_date="2027-06-17", repeat_pattern="none")
    review = staff_client.post(move_path, data=move)
    assert staff_client.post(move_path, data={"confirmation_token": _token(review)}).status_code == 302

    handlers = _register_and_capture(app)
    slack = MagicMock()
    slack.users_info.return_value = {"user": {"profile": {"email": tech_user.email}}}
    body = {
        "user": {"id": "U123"}, "view": {"id": "V123"},
        "actions": [{"value": f"series:{series.id}:2027-06-22"}],
    }
    handlers["action:reservation_cancel_start"](ack=MagicMock(), body=body, client=slack)
    assert slack.views_update.call_args.kwargs["view"]["callback_id"] == "reservation_cancel_confirm"
    handlers["action:reservation_cancel_confirm"](ack=MagicMock(), body=body, client=slack)
    assert slack.views_update.call_args.kwargs["view"]["callback_id"] == "reservation_canceled"
    handlers["action:reservation_cancel_confirm"](ack=MagicMock(), body=body, client=slack)
    assert slack.views_update.call_args.kwargs["view"]["callback_id"] == "reservation_error"

    cancel_path = f"/admin/reservations/occurrence/series:{series.id}:2027-06-29/cancel"
    review = staff_client.post(cancel_path, data={"scope": "cutoff"})
    assert b"1 occurrence will be canceled" in review.data
    assert staff_client.post(cancel_path, data={"scope": "cutoff", "confirmation_token": _token(review)}).status_code == 302
    assert db.session.get(ReservationSeries, series.id).cutoff_on == date(2027, 6, 29)

    history = staff_client.get("/admin/reservations?starts_on=2027-06-01&ends_on=2027-06-30&calendar_date=2027-06-17")
    assert b"Series occurrence on 2027-06-15" in history.data
    assert b"Canceled future occurrences from 2027-06-29" in history.data
    assert b"Cancel this and following" in history.data
    _, published = static_page_service.generate_reservations()
    assert "Private recurring notes" not in published and "series:" not in published
    assert {(event["resource"], event["start"]) for event in json.loads(published)["events"]} == {
        ("tool", "2027-06-01T18:00:00"), ("tool", "2027-06-08T18:00:00"), ("other", "2027-06-17T18:00:00"),
    }
    assert len(db.session.scalars(db.select(ReservationOccurrenceException)).all()) == 3


def test_all_equipment_confirmation_rechecks_scope_and_rejects_tampering(
    staff_client, make_area, make_equipment, monkeypatch,
):
    _set_clock(monkeypatch)
    area = make_area()
    first = make_equipment(area=area)
    second = make_equipment(name="Later Tool", area=area)
    create_reservation_settings(first)
    settings = create_reservation_settings(second, slug="later", enabled=False)
    data = _form(0, 0, reservation_type="admin_hold", repeats_through="2027-06-01")
    review = staff_client.post("/admin/reservations/new", data=data)
    token = _token(review)
    assert b"1 currently reservable" in review.data
    assert staff_client.post("/admin/reservations/series/confirm", data={"confirmation_token": token + "!"}).status_code == 302
    settings.reservations_enabled = True
    db.session.commit()
    stale = staff_client.post("/admin/reservations/series/confirm", data={"confirmation_token": token})
    assert b"Coverage or conflicts changed" in stale.data
    assert b"2 currently reservable" in stale.data
    assert staff_client.post("/admin/reservations/series/confirm", data={"confirmation_token": _token(stale)}).status_code == 302
    hold = db.session.scalars(db.select(ReservationSeries)).one()
    assert hold.all_equipment and hold.equipment_id is None
    assert staff_client.get(f"/admin/reservations/occurrence/series:{hold.id}:2027-06-01/edit").status_code == 302

    history = staff_client.get("/admin/reservations?starts_on=2027-06-01&ends_on=2027-06-01&calendar_date=2027-06-01")
    match = re.search(rb'id="admin-reservation-calendar-data">(.*?)</script>', history.data, flags=re.S)
    data = json.loads(match.group(1))
    assert data["pagination"]["total"] == 1
    assert {event["resource"] for event in data["events"]} == {str(first.id), str(second.id)}
    assert len({event["detailId"] for event in data["events"]}) == 1


@pytest.mark.parametrize("reservation_type, repeat_pattern", [("member", "weekly"), ("admin_hold", "none")])
def test_all_equipment_rejects_member_and_nonrecurring_requests(
    staff_client, staff_user, make_equipment, reservation_type, repeat_pattern,
):
    create_reservation_settings(make_equipment())
    response = staff_client.post("/admin/reservations/new", data=_form(
        0, staff_user.id, reservation_type=reservation_type, repeat_pattern=repeat_pattern,
    ))
    assert b"All equipment is available for recurring admin holds only" in response.data
    assert db.session.scalar(db.select(db.func.count()).select_from(ReservationSeries)) == 0


def test_member_cannot_submit_admin_series_operations(client, make_equipment):
    member = _create_user("member")
    client.post("/auth/login", data={"username": member.username, "password": "testpass"})
    tool = make_equipment()
    create_reservation_settings(tool)
    assert client.post("/admin/reservations/new", data=_form(tool.id, member.id)).status_code == 403
    assert client.post("/admin/reservations/series/confirm", data={"confirmation_token": "invalid"}).status_code == 403


def test_standing_overlap_requires_explicit_approval_and_an_unexpired_review(
    staff_client, staff_user, make_equipment, monkeypatch,
):
    _set_clock(monkeypatch)
    equipment = make_equipment()
    create_reservation_settings(equipment)
    date_limit = {"repeats_through": "2027-06-01"}
    initial = staff_client.post("/admin/reservations/new", data=_form(
        0, 0, reservation_type="admin_hold", **date_limit,
    ))
    assert staff_client.post("/admin/reservations/series/confirm", data={
        "confirmation_token": _token(initial),
    }).status_code == 302
    hold = db.session.scalars(db.select(ReservationSeries)).one()
    proposal = _form(equipment.id, staff_user.id, **date_limit)
    preview = staff_client.post("/admin/reservations/new", data=proposal)
    payload = _series_serializer().loads(_token(preview))
    with monkeypatch.context() as clock:
        clock.setattr(TimestampSigner, "get_timestamp", lambda _: 100)
        expired = _series_serializer().dumps(payload)
    response = staff_client.post("/admin/reservations/series/confirm", data={
        "confirmation_token": expired, "approve_series": hold.id,
    }, follow_redirects=True)
    assert b"expired or is invalid" in response.data

    preview = staff_client.post("/admin/reservations/new", data=proposal)
    needs_approval = staff_client.post("/admin/reservations/series/confirm", data={
        "confirmation_token": _token(preview),
    })
    assert b"Approve each standing overlap" in needs_approval.data
    assert staff_client.post("/admin/reservations/series/confirm", data={
        "confirmation_token": _token(needs_approval), "approve_series": hold.id,
    }).status_code == 302
    created = db.session.scalars(db.select(ReservationSeries).where(ReservationSeries.id != hold.id)).one()
    assert created.equipment_id == equipment.id
