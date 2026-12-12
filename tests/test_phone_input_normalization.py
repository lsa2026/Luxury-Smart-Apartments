import pytest

from apps.core.phone_numbers import (
    InvalidPhoneNumber,
    normalize_booking_phone,
    normalize_comparison_phone,
    normalize_phone_number,
)


@pytest.mark.parametrize(
    "raw,region,expected",
    [
        ("\u202a+966\u00a050\u200b123 4567\u202c", "SA", "+966501234567"),
        ("\u2066＋٩٦٦ ٥٠ ١٢٣ ٤٥٦٧\u2069", "", "+966501234567"),
        ("\ufeff۰۰۹۶۶ ۵۰ ۱۲۳ ۴۵۶۷\u200f", "SA", "+966501234567"),
        ("\u200e966\u206050–123−4567", "SA", "+966501234567"),
        ("(050) 123-4567", "", "+966501234567"),
        ("\u061c0044 (20) 7946 0958", "SA", "+442079460958"),
        ("\u2067+1 (416) 555-1234\u2069", "SA", "+14165551234"),
        ("\u202a02 36618 300\u202c", "IT", "+390236618300"),
    ],
)
def test_copy_formatting_is_not_part_of_phone_identity(raw, region, expected):
    assert normalize_booking_phone(raw, default_region=region) == expected
    assert normalize_comparison_phone(expected) == expected


@pytest.mark.parametrize(
    "raw",
    ["050ABC1234567", "++966501234567", "+966501234567 ext 1", "0501234567/0507654321"],
)
def test_format_cleanup_never_turns_other_content_into_a_valid_number(raw):
    with pytest.raises(InvalidPhoneNumber):
        normalize_booking_phone(raw)


def test_international_only_callers_keep_their_prefix_requirement():
    with pytest.raises(InvalidPhoneNumber):
        normalize_phone_number("\u2066050 123 4567\u2069")
    assert normalize_phone_number("\u202a+966 50 123 4567\u202c") == "+966501234567"
