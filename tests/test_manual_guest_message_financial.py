from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.exceptions import ValidationError

from apps.notifications import manual_guest_source as source
from apps.payments.models import PaymentAttempt
from tests import test_manual_guest_messages as site_fixtures
from tests import test_payment_request_source as payment_fixtures
from tests import test_reservation_payment_links as link_fixtures

manual_settings = site_fixtures.manual_settings
owner = site_fixtures.owner
fresh = payment_fixtures.fresh
isolated_settings = link_fixtures.isolated_settings
delivery, paid = payment_fixtures.delivery, payment_fixtures.paid

pytestmark = pytest.mark.django_db


def provider_for(reservation):
    intent = reservation.booking_intent
    prop = reservation.property
    prop.time_zone_name = "Asia/Riyadh"
    prop.check_in_time_start, prop.check_out_time = 15, 12
    prop.save(update_fields=["time_zone_name", "check_in_time_start", "check_out_time"])
    raw = {
        "status": "success",
        "result": {
            "id": reservation.hostaway_reservation_id,
            "listingMapId": reservation.hostaway_listing_map_id,
            "channelId": 2000,
            "channelName": "Direct",
            "status": "new",
            "arrivalDate": reservation.check_in.isoformat(),
            "departureDate": reservation.check_out.isoformat(),
            "numberOfGuests": reservation.guests,
            "currency": reservation.currency,
            "totalPrice": str(reservation.total_price),
            "guestLocale": intent.language,
            "guestName": f"{intent.guest_first_name} {intent.guest_last_name}",
            "phone": intent.guest_phone,
        },
    }
    return Mock(get_reservation_invoice_data=Mock(return_value=raw))


@pytest.mark.parametrize("kind", ["link", "receipt"])
@pytest.mark.parametrize("old_status", ["accepted", "unknown"])
def test_manual_copy_reuses_truth_without_changing_original_delivery_or_money(
    fresh, owner, kind, old_status
):
    reservation, request = fresh
    if kind == "receipt":
        paid(reservation, request)
    original = delivery(request, kind)
    original.status = old_status
    original.save(update_fields=["status"])
    count = PaymentAttempt.objects.count()
    row = source.create(
        SimpleNamespace(user=owner),
        reservation.hostaway_reservation_id,
        "en",
        "payment_link" if kind == "link" else "payment_confirmation",
        client=provider_for(reservation),
    )
    assert row.source_snapshot["financial"]["binding"]["request_id"] == str(request.pk)
    assert row.source_snapshot["values"]["amount"] == f"{request.amount_sar:.2f}"
    assert row.language == "en" and row.confirmed_at is None
    original.refresh_from_db()
    assert (original.status, original.sequence) == (old_status, 1)
    assert PaymentAttempt.objects.count() == count


@pytest.mark.parametrize("status", ["refunded", "partially_refunded", "review", "unknown"])
def test_receipt_never_uses_paid_boolean_instead_of_verified_current_money(fresh, owner, status):
    reservation, request = fresh
    attempt = paid(reservation, request)
    delivery(request, "receipt")
    attempt.status = status
    attempt.save(update_fields=["status"])
    with pytest.raises(ValidationError):
        source.create(
            SimpleNamespace(user=owner),
            reservation.hostaway_reservation_id,
            "ar",
            "payment_confirmation",
            client=provider_for(reservation),
        )


@pytest.mark.parametrize("kind", ["link", "receipt"])
def test_manual_financial_copy_does_not_need_an_original_delivery(fresh, owner, kind):
    from apps.payments.models import PaymentRequestDelivery

    reservation, request = fresh
    if kind == "receipt":
        paid(reservation, request)
    assert not PaymentRequestDelivery.objects.exists()
    row = source.create(
        SimpleNamespace(user=owner),
        reservation.hostaway_reservation_id,
        "ar",
        "payment_link" if kind == "link" else "payment_confirmation",
        client=provider_for(reservation),
    )
    assert row.source_snapshot["financial"]["binding"]["request_id"] == str(request.pk)
    assert "delivery_id" not in row.source_snapshot["financial"]["binding"]
    assert not PaymentRequestDelivery.objects.exists()
