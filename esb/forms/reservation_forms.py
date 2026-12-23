"""Administrative reservation workflow forms."""

from flask_wtf import FlaskForm
from wtforms import (
    DateField,
    HiddenField,
    SelectField,
    SubmitField,
    TextAreaField,
    TimeField,
)
from wtforms.validators import DataRequired, InputRequired, Length, NumberRange, Optional, ValidationError

from esb.forms.duration_field import DurationMinutesField
from esb.models.reservation import RESERVATION_TYPE_ADMIN_HOLD, RESERVATION_TYPE_MEMBER


class AdminReservationCreateForm(FlaskForm):
    reservation_type = SelectField(
        "Reservation type",
        choices=[
            (RESERVATION_TYPE_MEMBER, "Member reservation"),
            (RESERVATION_TYPE_ADMIN_HOLD, "Admin hold"),
        ],
        validators=[DataRequired()],
    )
    equipment_id = SelectField("Equipment", coerce=int, validators=[InputRequired()])
    owner_user_id = SelectField("Member", coerce=int, validators=[Optional()])
    start_date = DateField("Start date", validators=[DataRequired()], format="%Y-%m-%d")
    start_time = TimeField("Start time", validators=[DataRequired()], format="%H:%M")
    repeat_pattern = SelectField("Repeat", choices=[
        ("none", "Does not repeat"), ("weekly", "Weekly"),
        ("monthly_by_date", "Monthly by date"), ("monthly_by_weekday", "Monthly by weekday"),
    ], default="none")
    repeat_end = SelectField("Repeats", choices=[
        ("until_canceled", "Until canceled"), ("through_date", "Through a date"),
    ], default="until_canceled")
    repeats_through = DateField("Last date", validators=[Optional()], format="%Y-%m-%d")
    duration_minutes = DurationMinutesField(
        "Duration",
        validators=[InputRequired(), NumberRange(min=1)],
    )
    notes = TextAreaField("Note", validators=[DataRequired(), Length(max=5000)])
    submit = SubmitField("Review reservation")

    def validate_equipment_id(self, field):
        if field.data == 0 and (
            self.reservation_type.data != RESERVATION_TYPE_ADMIN_HOLD or self.repeat_pattern.data == "none"
        ):
            raise ValidationError("All equipment is available for recurring admin holds only.")

    def validate_repeat_pattern(self, field):
        if field.data != "none" and not getattr(self, "allow_repeat", False):
            raise ValidationError("Edit the individual booking or create a new series.")

    def validate_repeat_end(self, field):
        if self.repeat_pattern.data != "none" and field.data == "through_date":
            if not self.repeats_through.data:
                raise ValidationError("Choose the last date.")
            if self.start_date.data and self.repeats_through.data < self.start_date.data:
                raise ValidationError("The last date must be on or after the first date.")

    def validate_owner_user_id(self, field):
        if (
            self.reservation_type.data == RESERVATION_TYPE_MEMBER
            and not field.data
            and not getattr(self, "allow_slack_owner", False)
        ):
            raise ValidationError("Select an active member for this reservation.")


class AdminReservationConfirmationForm(FlaskForm):
    confirmation_token = HiddenField(validators=[DataRequired()])
    submit = SubmitField("Create reservation")


class AdminReservationCancelRequestForm(FlaskForm):
    submit = SubmitField("Cancel reservation")


class AdminReservationCancelConfirmationForm(FlaskForm):
    confirmation_token = HiddenField(validators=[DataRequired()])
    submit = SubmitField("Cancel reservation")
