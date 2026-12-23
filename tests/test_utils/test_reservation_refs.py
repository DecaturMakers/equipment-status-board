from datetime import date

import pytest

from esb.utils.exceptions import ValidationError
from esb.utils.reservation_refs import (
    SeriesOccurrenceRef,
    format_reservation_reference,
    parse_reservation_reference,
)


def test_concrete_reference_keeps_existing_integer_ids():
    assert parse_reservation_reference(42) == 42
    assert format_reservation_reference(42) == "42"
    assert parse_reservation_reference("42") == 42


def test_occurrence_reference_round_trips_original_local_date():
    occurrence = SeriesOccurrenceRef(42, date(2028, 2, 29))
    encoded = format_reservation_reference(occurrence)
    assert encoded == "series:42:2028-02-29"
    assert parse_reservation_reference(encoded) == occurrence


@pytest.mark.parametrize(
    "value",
    [
        None, True, 0, -1, 2**31, "2147483648", "", " 42", "+42", "42.0", "４２",
        "series", "series:42", "series:42:", "series:0:2028-02-29", "series:foo:2028-02-29",
        "series:42:2027-02-29", "series:42:20280229", "series:42:2028-W09-2", "series:42:2028-02-29:1",
    ],
)
def test_malformed_reservation_references_are_rejected(value):
    with pytest.raises(ValidationError):
        parse_reservation_reference(value)
