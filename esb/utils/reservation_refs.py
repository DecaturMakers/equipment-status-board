"""Action identifiers for concrete reservations and generated occurrences."""

import re
from dataclasses import dataclass
from datetime import date

from esb.utils.exceptions import ValidationError


@dataclass(frozen=True, slots=True)
class SeriesOccurrenceRef:
    series_id: int
    original_local_date: date


ReservationReference = int | SeriesOccurrenceRef


def format_reservation_reference(reference: ReservationReference) -> str:
    """Encode a reference for an action URL or Slack button."""
    if isinstance(reference, SeriesOccurrenceRef):
        return f"series:{reference.series_id}:{reference.original_local_date.isoformat()}"
    return str(reference)


def parse_reservation_reference(value: str | int) -> ReservationReference:
    """Parse an action reference. Callers still check existence and authorization."""
    if isinstance(value, str) and value.startswith("series:"):
        series_id, _, local_date = value.removeprefix("series:").partition(":")
        try:
            original_date = date.fromisoformat(local_date)
        except ValueError as error:
            raise ValidationError("Invalid reservation occurrence date.") from error
        if original_date.isoformat() != local_date:
            raise ValidationError("Invalid reservation occurrence date.")
        return SeriesOccurrenceRef(_parse_id(series_id), original_date)
    return _parse_id(value)


def _parse_id(value: str | int) -> int:
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,9}", value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 2**31 - 1:
        raise ValidationError("Invalid reservation ID.")
    return value
