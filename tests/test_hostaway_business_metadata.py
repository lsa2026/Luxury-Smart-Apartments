"""Identity/ledger compatibility. The old HA field sender has been removed."""

from unittest.mock import Mock

import pytest
from django.db import DatabaseError, transaction

from apps.core.hostaway_purchase_identity import metadata_operation_locked, stored_pin
from apps.core.models import MarketingEventReceipt
from apps.core.paid_feed_models import PaidPurchaseIdentity
from apps.reservations.models import HostawayReservationOperation
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import source_settings, stay  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]


def operation(local):
    with transaction.atomic():
        return metadata_operation_locked(local)


def test_pin_immutable_in_database_but_revision_denial_test_facts_remain_mutable():
    local, _, _ = stay()
    op = operation(local)
    pin = stored_pin(local)
    ctx = {**op.ads_context, "hint_generation": 2, "current_test": True, "denied": True}
    HostawayReservationOperation.objects.filter(pk=op.pk).update(ads_context=ctx)
    with pytest.raises(DatabaseError), transaction.atomic():
        HostawayReservationOperation.objects.filter(pk=op.pk).update(
            ads_context={"identity": {**pin, "order_id": "e" * 40}}
        )
    assert stored_pin(local) == pin
    assert not MarketingEventReceipt.objects.exists() and not PaidPurchaseIdentity.objects.exists()


def test_legacy_unknown_create_cannot_be_adopted_by_metadata():
    local, _, _ = stay()
    HostawayReservationOperation.objects.create(
        reservation=local,
        operation_type="create_reservation",
        status="unknown",
        attempt_count=1,
        idempotency_key="synthetic-unknown",
        request_fingerprint="a" * 64,
    )
    with pytest.raises(ValueError, match="creation_unresolved"):
        operation(local)


def test_pinned_identity_is_shared_by_site_projection_and_browser_receipt_without_new_order():
    from apps.core.hostaway_purchase_identity import pinned_order
    from apps.core.site_paid_purchase import _order_for
    from apps.payments.purchase_receipts import receipt_for

    local, _, attempt = stay()
    operation(local)
    pinned = pinned_order(local)
    assert _order_for(local, attempt) == pinned
    receipt = receipt_for(attempt)
    assert receipt.object_reference_hash == pinned and receipt_for(attempt).pk == receipt.pk
    assert MarketingEventReceipt.objects.count() == 1 and not PaidPurchaseIdentity.objects.exists()


def test_old_prepared_zero_attempt_create_is_not_silently_pinned(settings):
    from apps.core.hostaway_purchase_identity import pin_creation_locked

    local, _, _ = stay()
    local.hostaway_reservation_id = None
    local.normalized_status = "pending"
    local.save()
    op = HostawayReservationOperation.objects.create(
        reservation=local,
        operation_type="create_reservation",
        idempotency_key="old-zero-attempt",
        request_fingerprint="a" * 64,
    )
    settings.ADS_HOSTAWAY_IDENTITY_ENABLED = True
    assert pin_creation_locked(op, local, created=False) is None
    assert not stored_pin(local)


@pytest.mark.parametrize("lost_response", [False, True])
def test_first_create_carries_same_pin_and_unknown_post_is_never_replayed(settings, lost_response):
    from apps.core.direct_ads_identity_contract import parse_marker
    from apps.integrations.hostaway.exceptions import HostawayTimeoutError
    from apps.reservations.services.hostaway_booking import (
        HostawayBookingService,
        prepare_local_reservation,
    )
    from tests.test_hostaway_booking_phase5 import (
        AvailabilityStub,
        complete_availability,
        create_result,
        make_intent,
        successful_payment,
    )

    intent = make_intent(listing_map_id=315814)
    local = prepare_local_reservation(intent)
    successful_payment(intent)
    provider = Mock()
    provider.create_reservation_with_price_details.side_effect = (
        HostawayTimeoutError("synthetic") if lost_response else [create_result(local)]
    )
    settings.ADS_HOSTAWAY_IDENTITY_ENABLED = True
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    settings.HOSTAWAY_DIRECT_CHANNEL_ID = 2000
    service = HostawayBookingService(
        client=provider,
        availability_service=AvailabilityStub(complete_availability(intent)),
    )
    first = service.create_hostaway_reservation(local)
    assert first.code in {"confirmed", "hostaway_create_uncertain"}, first.code
    second = service.create_hostaway_reservation(first.reservation)
    assert provider.create_reservation_with_price_details.call_count == 1
    request = provider.create_reservation_with_price_details.call_args.args[0]
    assert parse_marker(request.host_note) == stored_pin(local)
    assert second.code == ("hostaway_create_uncertain" if lost_response else "already_confirmed")
    assert not MarketingEventReceipt.objects.exists()
