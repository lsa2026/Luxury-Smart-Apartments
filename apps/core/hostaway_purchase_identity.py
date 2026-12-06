"""One immutable portable Site order; financial qualification remains separate."""

import secrets

from django.conf import settings

from apps.payments.models import PaymentAttempt
from apps.reservations.models import HostawayReservationOperation, Reservation

from .booking_register_payload import site_alias
from .direct_ads_identity_contract import VERSION, validate_pin
from .models import MarketingEventReceipt
from .paid_feed_models import PaidPurchaseIdentity
from .paid_source_identity import source_record_key
from .site_paid_purchase import RIYADH_LISTINGS


def in_scope(reservation):
    listing = reservation.hostaway_listing_map_id or (
        reservation.property.hostaway_listing_map_id if reservation.property_id else None
    )
    return reservation.source_type == "direct_website" and listing in RIYADH_LISTINGS


def stored_pin(reservation):
    if not isinstance(reservation, Reservation):
        return None
    pins = [
        validate_pin(ctx["identity"])
        for ctx in reservation.hostaway_operations.values_list("ads_context", flat=True)
        if ctx.get("identity")
    ]
    if pins and any(pin != pins[0] for pin in pins):
        raise ValueError("ads_identity_operation_conflict")
    return pins[0] if pins else None


def pinned_order(reservation):
    pin = stored_pin(reservation)
    return pin["order_id"] if pin else None


def original_pin(reservation):
    prior = stored_pin(reservation)
    if prior:
        return prior
    order = None
    if reservation.hostaway_reservation_id:
        canonical = PaidPurchaseIdentity.objects.filter(
            pk=source_record_key(reservation.hostaway_reservation_id)
        ).first()
        order = canonical.order_id if canonical else None
    if order is None:
        hashes = {MarketingEventReceipt.reference_hmac(reservation.public_reference)}
        for a in PaymentAttempt.objects.filter(booking_intent_id=reservation.booking_intent_id):
            if (
                a.payment_request_id
                and not a.modification_request_id
                and not (a.payment_request.modification_request_id)
            ):
                hashes.add(MarketingEventReceipt.reference_hmac(f"payment-link-capture:{a.pk}"))
        receipts = set(
            MarketingEventReceipt.objects.filter(
                event_name="purchase",
                object_reference_hash__in=hashes,
            ).values_list("object_reference_hash", flat=True)
        )
        if len(receipts) > 1:
            raise ValueError("ads_identity_original_receipt_conflict")
        order = (
            next(iter(receipts))
            if receipts
            else MarketingEventReceipt.reference_hmac(reservation.public_reference)
        )
    return validate_pin(
        {"contract_version": VERSION, "site_alias": site_alias(reservation.pk), "order_id": order}
    )


def pin_creation_locked(operation, reservation, *, created):
    """Caller owns Reservation/operation row locks, before first provider POST."""
    if operation.ads_context.get("identity"):
        return validate_pin(operation.ads_context["identity"])
    if not created:
        return None
    if not settings.ADS_HOSTAWAY_IDENTITY_ENABLED or not in_scope(reservation):
        return None
    if operation.attempt_count or reservation.hostaway_reservation_id:
        return None
    pin = original_pin(reservation)
    operation.ads_context = {**operation.ads_context, "identity": pin}
    operation.save(update_fields=["ads_context", "updated_at"])
    return pin


def metadata_operation_locked(reservation):
    """Caller holds Reservation row lock; no receipt or financial identity write."""
    if reservation.hostaway_operations.filter(
        operation_type="create_reservation",
        status__in=["unknown", "in_progress"],
    ).exists():
        raise ValueError("ads_identity_creation_unresolved")
    operation, _ = HostawayReservationOperation.objects.select_for_update().get_or_create(
        reservation=reservation,
        operation_type=HostawayReservationOperation.OperationType.BUSINESS_METADATA,
        defaults={"idempotency_key": secrets.token_urlsafe(32), "request_fingerprint": "0" * 64},
    )
    if not operation.ads_context.get("identity"):
        pin = original_pin(reservation)
        operation.ads_context = {**operation.ads_context, "identity": pin}
        operation.save(update_fields=["ads_context", "updated_at"])
    return operation
