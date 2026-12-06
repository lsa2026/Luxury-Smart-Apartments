import json

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.core.attribution_models import BookingAttribution
from apps.core.models import MarketingEventReceipt
from apps.core.purchase_correlation import read_hostaway_purchase
from tests.test_payment_link_purchase_receipts import paid
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]


@pytest.fixture(autouse=True)
def production_capture(settings):
    settings.HYPERPAY_ENVIRONMENT = "production"


@pytest.mark.parametrize("bad", [True, -1, 0, "1 OR 1=1", "١٢٣", "1.2", None])
def test_invalid_identity_rejected(bad):
    with pytest.raises(ValueError):
        read_hostaway_purchase(bad)


def test_missing_site_is_not_offline_send_authority():
    result = read_hostaway_purchase(99999991)
    assert result["correlation_state"] == "not_in_site"
    assert result["dispatch_allowed"] is False and result["website_transaction_id_exact"] is None


def test_no_receipt_is_not_created_or_mislabelled_unsent():
    reservation, _, attempt = paid()
    with CaptureQueriesContext(connection) as queries:
        result = read_hostaway_purchase(reservation.hostaway_reservation_id)
    assert result["correlation_state"] == "site_no_receipt"
    assert result["website_transaction_id_exact"] is None
    assert result["site_hyperpay_history_present"] is True
    assert result["payment_evidence"][0]["verified_at"] == attempt.verified_at.isoformat()
    assert all(q["sql"].lstrip().upper().startswith("SELECT") for q in queries)
    assert not MarketingEventReceipt.objects.exists()
    wire = json.dumps(result)
    for private in (
        reservation.public_reference,
        reservation.booking_intent.guest_email,
        reservation.booking_intent.guest_phone,
        str(attempt.pk),
    ):
        assert private not in wire


@pytest.mark.parametrize("state", ["prepared", "emitted", "blocked"])
@pytest.mark.parametrize("scope", ["reservation", "capture"])
def test_existing_identity_and_state_preserved(state, scope):
    reservation, _, attempt = paid()
    source = (
        reservation.public_reference
        if scope == "reservation"
        else f"payment-link-capture:{attempt.pk}"
    )
    row = MarketingEventReceipt.objects.create(
        event_name="purchase",
        object_type="synthetic",
        object_reference_hash=MarketingEventReceipt.reference_hmac(source),
        status=state,
    )
    before = tuple(
        MarketingEventReceipt.objects.values_list("pk", "status", "object_reference_hash")
    )
    result = read_hostaway_purchase(reservation.hostaway_reservation_id)
    assert result["website_transaction_id_exact"] == row.object_reference_hash
    assert result["purchase_receipts"][0]["scope"] == scope
    assert result["purchase_receipts"][0]["status"] == state
    assert result["dispatch_allowed"] is False
    assert (
        tuple(MarketingEventReceipt.objects.values_list("pk", "status", "object_reference_hash"))
        == before
    )


def test_multiple_captures_are_not_flattened_into_one_booking_transaction():
    reservation, _, attempt = paid()
    for source in (reservation.public_reference, f"payment-link-capture:{attempt.pk}"):
        MarketingEventReceipt.objects.create(
            event_name="purchase",
            object_type="synthetic",
            object_reference_hash=MarketingEventReceipt.reference_hmac(source),
        )
    result = read_hostaway_purchase(reservation.hostaway_reservation_id)
    assert result["correlation_state"] == "multiple_transactions"
    assert result["website_transaction_id_exact"] is None and len(result["purchase_receipts"]) == 2


def test_admin_creation_does_not_imply_no_website_purchase():
    reservation, _, _ = paid()
    BookingAttribution.objects.create(
        quote=reservation.booking_intent.quote,
        closure_method="admin_other",
        linkage="staff_reported",
    )
    result = read_hostaway_purchase(reservation.hostaway_reservation_id)
    assert result["closure_method"] == "admin_other" and result["site_hyperpay_history_present"]
    assert not result["raw_click_ids_available"] and not result["stored_ec_export_available"]
