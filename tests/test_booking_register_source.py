"""Source corrections are synthetic; no real booking, payment or Google request."""

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from apps.core.hostaway_paid_purchase import evaluate_paid_booking, paid_charge_summary
from apps.core.site_paid_purchase import booking_matching_hashes, matching_hashes
from tests.test_hostaway_paid_source import charge, raw

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "phone,region",
    [
        ("+442079460958", None),
        ("00442079460958", None),
        ("442079460958", None),
        ("02079460958", "GB"),
        ("٠٢٠٧٩٤٦٠٩٥٨", "GB"),
    ],
)
def test_source_phone_notation_without_country_guess(phone, region):
    assert (
        matching_hashes("", phone, phone_region=region)[1]
        == hashlib.sha256(b"+442079460958").hexdigest()
    )


@pytest.mark.parametrize("phone", ["02079460958", "0501234567", "call +442079460958", ""])
def test_national_phone_without_proven_region_and_corrupt_text_are_not_guessed(phone):
    assert matching_hashes("", phone)[1] == ""


def test_empty_or_invalid_intent_fields_fall_back_independently_to_same_booking_source():
    local = SimpleNamespace(
        booking_intent=SimpleNamespace(
            guest_email="first@example.invalid", guest_phone="invalid", guest_country_code=""
        )
    )
    assert booking_matching_hashes(
        local, {"guestEmail": "other@example.invalid", "phone": "02079460958", "guestCountry": "GB"}
    ) == matching_hashes("first@example.invalid", "+442079460958")


def test_installments_count_once_and_use_full_payment_completion_time():
    rows = [
        charge(
            id="part-1",
            amount="400",
            chargeDate="2026-12-01 10:00:00",
            transactions=[{"amount": 400, "status": "paid"}],
        ),
        charge(
            id="part-2",
            amount="600",
            chargeDate="2026-12-02 11:00:00",
            transactions=[{"amount": 600, "status": "paid"}],
        ),
    ]
    result = evaluate_paid_booking(raw(), rows)
    assert result["financial_verified"] and result["record_state"] == "purchase"
    assert result["conversion_time"] == datetime(2026, 12, 2, 11, tzinfo=UTC)
    assert str(result["conversion_value"]) == "1000"


@pytest.mark.parametrize("status", ["completed", "checked_out", "checked_in", "confirmed"])
def test_completed_stay_is_not_a_cancellation(status):
    source = raw()
    source["result"]["status"] = status
    assert evaluate_paid_booking(source, [charge()])["financial_verified"]


@pytest.mark.parametrize("status", ["cancelled", "inquiry", "pending", "unknown"])
def test_real_cancellation_or_unconfirmed_booking_still_cannot_qualify(status):
    source = raw()
    source["result"]["status"] = status
    result = evaluate_paid_booking(source, [charge()])
    assert not result["financial_verified"]
    assert "reservation_not_active" in result["withheld_reasons"]


@pytest.mark.parametrize(
    "rows",
    [
        [charge(amount="900")],
        [charge(amount="1100")],
        [charge(currency="USD")],
        [charge(), charge(id="refund-1", type="refund", status="succeeded", amount="-100")],
        [charge(), charge(id="pending", status="awaiting", amount="100")],
    ],
)
def test_installment_support_does_not_erase_real_financial_discrepancies(rows):
    result = evaluate_paid_booking(raw(), rows)
    assert not result["financial_verified"] and result["record_state"] == "withheld"


def test_duplicate_charge_identity_cannot_be_counted_as_another_payment():
    with pytest.raises(ValueError, match="charge_collection_incomplete"):
        paid_charge_summary([charge(), charge()], "SAR")


@pytest.mark.parametrize(
    "explicit,status", [(None, "unknown"), ("partially_paid", "partially_paid")]
)
def test_charge_total_discrepancy_is_not_a_debt_without_explicit_payment_state(explicit, status):
    from apps.core.booking_register_payload import build_record

    source = raw()
    if explicit:
        source["result"]["paymentStatus"] = explicit
    value = build_record(document=source, charges=[charge(amount="900")], revision="e" * 40)[
        "booking"
    ]
    assert value["booking_total"] == "1000" and value["paid_total"] == "900"
    assert value["payment_status"] == status and not value["financial_verified"]
    if not explicit:
        assert "booking_value_mismatch" in value["eligibility_reasons"]
    assert value["record_state"] == "withheld"
