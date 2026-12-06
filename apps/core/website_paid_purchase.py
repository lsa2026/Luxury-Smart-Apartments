"""Current website payment projection; no receipt, payment or Google dispatch."""

from django.conf import settings

from apps.integrations.hostaway.reservation_validators import validate_reservation_response
from apps.payments.models import OfflinePaymentReceipt, PaymentAttempt
from apps.reservations.stay_extensions import booking_verified

from .models import MarketingEventReceipt
from .paid_feed_models import PaidPurchaseIdentity
from .paid_source_identity import source_record_key
from .site_paid_purchase import _order_for, _time_valid, evaluate_site_purchase, finish_candidate


def is_website_extension(reservation, snapshot):
    extension = getattr(reservation, "stay_extension", None)
    return bool(
        reservation.source_type == "direct_website"
        and extension
        and booking_verified(extension)
        and extension.previous_hostaway_reservation_id != snapshot.reservation_id
        and (not snapshot.extension_reference or snapshot.extension_reference == str(extension.pk))
    )


def evaluate_website_purchase(reservation, document, charges, *, previous=None):
    # The legacy evaluator still supplies identity/current-stay/refund/STOP guards.
    # Reconcile only the superseded original-price/capture rules below.
    from .hostaway_paid_purchase import paid_charge_summary

    snapshot = validate_reservation_response(document)
    row = evaluate_site_purchase(reservation, document, charges)
    reasons = set(row["withheld_reasons"])
    if snapshot.channel_id != 2000:
        reasons.add("origin_not_verified")
    if document["result"].get("isTest") in (True, 1, "1"):
        reasons.add("test_booking")
    if is_website_extension(reservation, snapshot):
        reasons.discard("extension_not_new_booking")

    attempts = (
        list(
            PaymentAttempt.objects.filter(booking_intent_id=reservation.booking_intent_id)
            .select_related("payment_request")
            .order_by("created_at", "pk")
        )
        if reservation.booking_intent_id
        else []
    )
    originals = [
        a
        for a in attempts
        if not a.modification_request_id
        and not (a.payment_request_id and a.payment_request.modification_request_id)
    ]
    known = {MarketingEventReceipt.reference_hmac(reservation.public_reference)}
    known.update(
        MarketingEventReceipt.reference_hmac(f"payment-link-capture:{a.pk}")
        for a in originals
        if a.payment_request_id
    )
    original_receipts = set(
        MarketingEventReceipt.objects.filter(
            event_name="purchase",
            object_reference_hash__in=known,
        ).values_list("object_reference_hash", flat=True)
    )
    if len(original_receipts) > 1:
        reasons.add("multiple_or_conflicting_transactions")
    else:
        # A historical incremental receipt is not a second original booking.
        reasons.discard("multiple_or_conflicting_transactions")

    payment = paid_charge_summary(charges, snapshot.currency)
    full_hostaway_payment = bool(
        not payment["issues"]
        and payment["paid_at"]
        and payment["paid_total"] == snapshot.total_price
        and snapshot.total_price > 0
    )
    if full_hostaway_payment:
        reasons.difference_update(
            {
                "no_verified_site_payment",
                "full_original_capture_not_verified",
                "financial_booking_revision",
                "modified_original_requires_review",
            }
        )
        successful_total = sum(a.amount for a in attempts if a.status == "succeeded")
        if (
            successful_total == snapshot.total_price
            and not OfflinePaymentReceipt.objects.filter(reservation=reservation).exists()
        ):
            reasons.discard("ambiguous_multiple_financial_sources")
        successful = [a for a in originals if a.status == "succeeded" and a.provider == "hyperpay"]
        dated = [a for a in successful if a.provider_payment_id and _time_valid(a.verified_at)]
        original_time = min((a.verified_at for a in dated), default=None)
        original_basis = "site_hyperpay_verified_at"
        if row["payment_basis"] == "owner_recorded_received_at":
            original_time, original_basis = row["conversion_time"], row["payment_basis"]
        row.update(
            conversion_time=original_time or payment["paid_at"],
            conversion_value=payment["paid_total"],
            currency_code=snapshot.currency,
            payment_basis=original_basis if original_time else "hostaway_paid_record_utc",
        )
    if any(
        a.provider == "hyperpay"
        and a.status == "succeeded"
        and (
            settings.HYPERPAY_ENVIRONMENT != "production"
            or (a.payment_request_id and a.payment_request.environment != "production")
        )
        for a in attempts
    ):
        reasons.add("site_payment_environment_unverified")

    prior = PaidPurchaseIdentity.objects.filter(
        pk=source_record_key(snapshot.reservation_id)
    ).first()
    successful_originals = [a for a in originals if a.status == "succeeded"]
    if prior and prior.owner == "website":
        row["order_id"] = prior.order_id
    elif len(original_receipts) == 1:
        row["order_id"] = next(iter(original_receipts))
    elif successful_originals:
        row["order_id"] = _order_for(reservation, successful_originals[0])
    else:
        # Same namespace as the existing browser sender; no receipt is created.
        row["order_id"] = MarketingEventReceipt.reference_hmac(reservation.public_reference)
    row.update(
        _hostaway_id=snapshot.reservation_id,
        hostaway_reservation_id=snapshot.reservation_id,
        _identity_owner=prior.owner if prior else "website",
    )
    row["financial_verified"] = bool(
        not reasons and row["conversion_time"] and row["conversion_value"] and row["order_id"]
    )
    row["record_state"] = "purchase" if row["financial_verified"] else "withheld"
    return finish_candidate(row, list(reasons), previous)
