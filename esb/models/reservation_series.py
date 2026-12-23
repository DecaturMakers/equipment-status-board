"""Recurring reservation rules for equipment."""

from datetime import UTC, datetime

from esb.extensions import db
from esb.models.reservation import RESERVATION_TYPE_MEMBER


class ReservationSeries(db.Model):
    """A rule anchored to a makerspace-local date and time."""

    __tablename__ = "reservation_series"
    __table_args__ = (
        db.CheckConstraint(
            "(reservation_type = 'member' AND user_id IS NOT NULL) "
            "OR (reservation_type = 'admin_hold' AND user_id IS NULL)",
            name="ck_reservation_series_type_owner",
        ),
        db.CheckConstraint(
            "(all_equipment = 0 AND equipment_id IS NOT NULL) "
            "OR (all_equipment = 1 AND equipment_id IS NULL AND reservation_type = 'admin_hold')",
            name="ck_reservation_series_equipment_scope",
        ),
        db.CheckConstraint(
            "pattern IN ('weekly', 'monthly_by_date', 'monthly_by_weekday')",
            name="ck_reservation_series_pattern",
        ),
        db.CheckConstraint("length(trim(notes)) > 0", name="ck_reservation_series_notes"),
        db.CheckConstraint("duration_minutes > 0", name="ck_reservation_series_duration"),
        db.CheckConstraint(
            "ends_on IS NULL OR ends_on >= starts_on",
            name="ck_reservation_series_end",
        ),
        db.CheckConstraint(
            "(cutoff_on IS NULL AND truncated_at IS NULL) "
            "OR (cutoff_on IS NOT NULL AND cutoff_on >= starts_on "
            "AND (ends_on IS NULL OR cutoff_on <= ends_on) AND truncated_at IS NOT NULL)",
            name="ck_reservation_series_cutoff",
        ),
        db.UniqueConstraint("confirmation_key", name="uq_reservation_series_confirmation_key"),
    )

    id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey("equipment.id"), nullable=True, index=True)
    all_equipment = db.Column(db.Boolean, nullable=False, default=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    reservation_type = db.Column(db.String(20), nullable=False, default=RESERVATION_TYPE_MEMBER)
    notes = db.Column(db.Text, nullable=False)
    starts_on = db.Column(db.Date, nullable=False)
    start_time = db.Column(db.Time, nullable=False)
    duration_minutes = db.Column(db.Integer, nullable=False)
    pattern = db.Column(db.String(20), nullable=False)
    ends_on = db.Column(db.Date, nullable=True)
    cutoff_on = db.Column(db.Date, nullable=True)
    truncated_at = db.Column(db.DateTime, nullable=True)
    truncated_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    previous_cutoffs = db.Column(db.JSON(none_as_null=True), nullable=True)
    overridden_policy_codes = db.Column(db.JSON, nullable=False, default=list)
    confirmation_key = db.Column(db.String(36), nullable=False)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(UTC))

    equipment = db.relationship("Equipment")
    user = db.relationship("User", foreign_keys=[user_id])
    created_by_user = db.relationship("User", foreign_keys=[created_by_user_id])
    truncated_by_user = db.relationship("User", foreign_keys=[truncated_by_user_id])


class ReservationOccurrenceException(db.Model):
    """Suppress a generated occurrence, optionally in favor of a concrete booking."""

    __tablename__ = "reservation_occurrence_exceptions"
    __table_args__ = (
        db.CheckConstraint(
            "(kind IN ('skipped', 'canceled') AND replacement_reservation_id IS NULL) "
            "OR (kind = 'replaced' AND replacement_reservation_id IS NOT NULL)",
            name="ck_reservation_occurrence_exception_kind",
        ),
        db.UniqueConstraint("replacement_reservation_id", name="uq_reservation_occurrence_replacement"),
    )

    series_id = db.Column(db.Integer, db.ForeignKey("reservation_series.id"), primary_key=True)
    original_local_date = db.Column(db.Date, primary_key=True)
    kind = db.Column(db.String(12), nullable=False)
    replacement_reservation_id = db.Column(db.Integer, db.ForeignKey("reservations.id"))
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    changed_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(UTC))

    series = db.relationship("ReservationSeries")
    replacement_reservation = db.relationship("Reservation")
    actor = db.relationship("User")
