"""add reservation series and occurrence exceptions

Revision ID: 3cb4f5b8e1a7
Revises: f6a7b8c9d0e1
"""

from alembic import op
import sqlalchemy as sa


revision = "3cb4f5b8e1a7"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "reservation_series",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("equipment_id", sa.Integer(), sa.ForeignKey("equipment.id"), nullable=True),
        sa.Column("all_equipment", sa.Boolean(), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("reservation_type", sa.String(20), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.Column("pattern", sa.String(20), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=True),
        sa.Column("cutoff_on", sa.Date(), nullable=True),
        sa.Column("truncated_at", sa.DateTime(), nullable=True),
        sa.Column(
            "truncated_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("previous_cutoffs", sa.JSON(), nullable=True),
        sa.Column("overridden_policy_codes", sa.JSON(), nullable=False),
        sa.Column("confirmation_key", sa.String(36), nullable=False),
        sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "(reservation_type = 'member' AND user_id IS NOT NULL) "
            "OR (reservation_type = 'admin_hold' AND user_id IS NULL)",
            name="ck_reservation_series_type_owner",
        ),
        sa.CheckConstraint(
            "(all_equipment = 0 AND equipment_id IS NOT NULL) "
            "OR (all_equipment = 1 AND equipment_id IS NULL AND reservation_type = 'admin_hold')",
            name="ck_reservation_series_equipment_scope",
        ),
        sa.CheckConstraint(
            "pattern IN ('weekly', 'monthly_by_date', 'monthly_by_weekday')",
            name="ck_reservation_series_pattern",
        ),
        sa.CheckConstraint("length(trim(notes)) > 0", name="ck_reservation_series_notes"),
        sa.CheckConstraint("duration_minutes > 0", name="ck_reservation_series_duration"),
        sa.CheckConstraint(
            "ends_on IS NULL OR ends_on >= starts_on",
            name="ck_reservation_series_end",
        ),
        sa.CheckConstraint(
            "(cutoff_on IS NULL AND truncated_at IS NULL) "
            "OR (cutoff_on IS NOT NULL AND cutoff_on >= starts_on "
            "AND (ends_on IS NULL OR cutoff_on <= ends_on) AND truncated_at IS NOT NULL)",
            name="ck_reservation_series_cutoff",
        ),
        sa.UniqueConstraint("confirmation_key", name="uq_reservation_series_confirmation_key"),
    )
    op.create_index("ix_reservation_series_equipment_id", "reservation_series", ["equipment_id"])
    op.create_table(
        "reservation_occurrence_exceptions",
        sa.Column("series_id", sa.Integer(), sa.ForeignKey("reservation_series.id"), primary_key=True),
        sa.Column("original_local_date", sa.Date(), primary_key=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("replacement_reservation_id", sa.Integer(), sa.ForeignKey("reservations.id")),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "(kind IN ('skipped', 'canceled') AND replacement_reservation_id IS NULL) "
            "OR (kind = 'replaced' AND replacement_reservation_id IS NOT NULL)",
            name="ck_reservation_occurrence_exception_kind",
        ),
        sa.UniqueConstraint("replacement_reservation_id", name="uq_reservation_occurrence_replacement"),
    )


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM reservation_series LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while reservation series exist.")
    op.drop_table("reservation_occurrence_exceptions")
    op.drop_table("reservation_series")
