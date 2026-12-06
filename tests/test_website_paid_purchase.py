"""Website-only owner rule, synthetic payments/contacts and no Google sends."""

from decimal import Decimal

import pytest

from apps.core.booking_register_payload import build_record
from apps.core.hostaway_paid_purchase import evaluate_source_record
from apps.core.models import MarketingEventReceipt
from apps.core.paid_feed_models import PaidPurchaseIdentity
from apps.core.paid_source_identity import source_record_key
from tests.test_hostaway_paid_source import charge, release_control
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import document, source_settings, stay  # noqa: F401
from tests.test_stay_extensions import create_child, setup_extension  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]


def charges_for(local, **changes):
    return [
        charge(
            reservationId=local.hostaway_reservation_id, amount=str(local.total_price), **changes
        )
    ]


def candidate(local, charges):
    return evaluate_source_record(
        local.hostaway_reservation_id, document(local), charges, reservation=local
    )


def record(local, charges):
    return build_record(local=local, document=document(local), charges=charges, revision="e" * 40)[
        "booking"
    ]


def test_missing_verification_time_uses_original_hostaway_paid_registration(settings):
    local, _, attempt = stay()
    attempt.verified_at = None
    attempt.save()
    settings.ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED = True
    release_control()
    result = record(local, charges_for(local))
    assert result["eligibility_status"] == "eligible"
    assert result["paid_at"] == "2026-01-01T12:30:00+00:00"
    assert result["paid_time_basis"] == "hostaway_paid_registration_utc"
    assert result["order_id"] == MarketingEventReceipt.reference_hmac(
        f"payment-link-capture:{attempt.pk}"
    )
    assert PaidPurchaseIdentity.objects.count() == 1
    assert not MarketingEventReceipt.objects.exists()
    assert record(local, charges_for(local))["order_id"] == result["order_id"]


def test_no_receipt_or_successful_site_attempt_can_use_actual_hostaway_payment(settings):
    local, _, attempt = stay()
    attempt.status = "failed"
    attempt.save()
    settings.ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED = True
    release_control()
    result = record(local, charges_for(local))
    assert result["eligibility_status"] == "eligible"
    assert result["order_id"] == MarketingEventReceipt.reference_hmac(local.public_reference)
    assert not MarketingEventReceipt.objects.exists()


def test_real_site_offline_receipt_projects_amount_received_time_and_known_zero_refunds(settings):
    local, _, _ = stay(offline=True)
    receipt = local.offline_payment_receipt
    settings.ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED = True
    release_control()
    result = record(local, [])
    assert result["eligibility_status"] == "eligible"
    assert result["paid_total"] == str(receipt.amount)
    assert result["paid_at"] == receipt.received_at.isoformat()
    assert result["paid_time_basis"] == "site_offline_received"
    assert result["refunded_total"] == "0"
    assert result["order_id"] == MarketingEventReceipt.reference_hmac(local.public_reference)
    assert not MarketingEventReceipt.objects.exists()


@pytest.mark.parametrize(
    "state", ["pending", "unknown", "review", "refunded", "partially_refunded"]
)
def test_actual_unresolved_or_refunded_capture_cannot_be_overridden_by_hostaway(state):
    local, _, attempt = stay()
    attempt.status = state
    attempt.save()
    result = candidate(local, charges_for(local))
    assert not result["financial_verified"]
    assert "unresolved_or_refunded_payment" in result["withheld_reasons"]


def test_production_booking_cannot_inherit_a_test_capture_from_paid_hostaway_summary():
    local, request, _ = stay()
    request.environment = "test"
    request.save()
    result = candidate(local, charges_for(local))
    assert not result["financial_verified"]
    assert "site_payment_environment_unverified" in result["withheld_reasons"]


def test_same_booking_increase_updates_current_value_with_existing_order_and_original_time(
    settings,
):
    local, _, attempt = stay()
    settings.ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED = True
    release_control()
    first = record(local, charges_for(local))
    original_time = attempt.verified_at
    old_total = local.total_price
    local.total_price += Decimal(100)
    local.save()
    rows = [
        charge(reservationId=local.hostaway_reservation_id, amount=str(old_total)),
        charge(
            id="increment",
            reservationId=local.hostaway_reservation_id,
            amount="100",
            chargeDate="2026-02-01 10:00:00",
        ),
    ]
    result = record(local, rows)
    assert result["eligibility_status"] == "eligible"
    assert result["conversion_value"] == str(local.total_price)
    assert result["paid_at"] == original_time.isoformat()
    assert result["order_id"] == first["order_id"]
    assert PaidPurchaseIdentity.objects.count() == 1
    assert not MarketingEventReceipt.objects.exists()


def test_existing_canonical_always_wins_without_rekeying_or_new_receipt():
    local, _, _ = stay()
    pinned = PaidPurchaseIdentity.objects.create(
        source_record_id=source_record_key(local.hostaway_reservation_id),
        order_id="ha-" + "a" * 64,
        owner="feed",
        source_basis="hostaway_paid_record_utc",
        policy_reference="synthetic-original",
    )
    result = record(local, charges_for(local))
    assert result["order_id"] == pinned.order_id and result["identity_owner"] == "feed"
    pinned.refresh_from_db()
    assert pinned.order_id == result["order_id"]
    assert not MarketingEventReceipt.objects.exists()


@pytest.mark.parametrize("change", [{"chargeDate": None}, {"amount": "1"}, {"currency": "USD"}])
def test_missing_financial_source_does_not_invent_payment_time_value_or_currency(change):
    local, _, attempt = stay()
    attempt.status = "failed"
    attempt.save()
    values = {
        "reservationId": local.hostaway_reservation_id,
        "amount": str(local.total_price),
        **change,
    }
    result = candidate(local, [charge(**values)])
    assert not result["financial_verified"]


def extension_stay(case, monkeypatch):
    create_child(case, monkeypatch)
    local = case.extension.reservation
    local.is_test = False
    local.hostaway_listing_map_id = 315814
    local.save()
    case.property.hostaway_listing_map_id = 315814
    case.property.save()
    return local


def test_independent_site_extension_uses_only_child_price_not_parent(
    setup_extension,  # noqa: F811
    monkeypatch,
    settings,
):
    local = extension_stay(setup_extension, monkeypatch)
    settings.ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED = True
    release_control()
    result = record(local, charges_for(local))
    assert result["origin_class"] == "site" and result["is_extension"]
    assert result["eligibility_status"] == "eligible"
    assert result["conversion_value"] == str(setup_extension.extension.draft.final_total_price)
    assert result["conversion_value"] != str(setup_extension.raw["totalPrice"])
    assert PaidPurchaseIdentity.objects.count() == 1
    assert not MarketingEventReceipt.objects.exists()


def test_unpaid_extension_is_saved_without_blanket_extension_exclusion(
    setup_extension,  # noqa: F811
    monkeypatch,
):
    local = extension_stay(setup_extension, monkeypatch)
    result = record(local, [])
    assert result["eligibility_status"] == "withheld" and not result["financial_verified"]
    assert result["paid_at"] is None
    assert "extension_not_new_booking" not in result["eligibility_reasons"]


def test_unlinked_extension_marker_still_requires_its_own_child_identity():
    local, _, _ = stay()
    doc = document(local, hostNote="EXT01:11111111-1111-4111-8111-111111111111")
    result = evaluate_source_record(
        local.hostaway_reservation_id, doc, charges_for(local), reservation=local
    )
    assert "extension_not_new_booking" in result["withheld_reasons"]
    assert not result["financial_verified"]
