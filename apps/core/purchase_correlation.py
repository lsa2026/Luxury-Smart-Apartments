"""Private, SELECT-only Site correlation for a proposed same-action Ads feed.

No endpoint, receipt creation, financial authorization, consent grant or sender.
Missing receipts stay missing; the caller must not treat them as unsent purchases.
"""

from .attribution_models import BookingAttribution
from .models import MarketingEventReceipt


def read_hostaway_purchase(hostaway_reservation_id):
    from apps.payments.models import OfflinePaymentReceipt, PaymentAttempt
    from apps.reservations.models import Reservation

    raw = str(hostaway_reservation_id)
    if isinstance(hostaway_reservation_id, bool) or not raw.isascii() or not raw.isdecimal():
        raise ValueError("invalid_hostaway_id")
    identity = int(raw)
    if not 0 < identity <= 9223372036854775807:
        raise ValueError("invalid_hostaway_id")
    base = {
        "contract_version": "site01-hostaway-purchase-correlation-1",
        "hostaway_reservation_id": str(identity),
        "dispatch_allowed": False,
        "correlation_state": "not_in_site",
        "website_transaction_id_exact": None,
        "purchase_receipts": [],
        "raw_click_ids_available": False,
        "stored_ec_export_available": False,
    }
    reservation = (
        Reservation.objects.select_related("booking_intent")
        .filter(hostaway_reservation_id=identity)
        .first()
    )
    if reservation is None:
        return base
    hashes = {MarketingEventReceipt.reference_hmac(reservation.public_reference): "reservation"}
    attempts = (
        list(
            PaymentAttempt.objects.filter(
                booking_intent_id=reservation.booking_intent_id
            ).select_related("payment_request")
        )
        if reservation.booking_intent_id
        else []
    )
    payments = []
    for attempt in attempts:
        if attempt.payment_request_id:
            hashes[MarketingEventReceipt.reference_hmac(f"payment-link-capture:{attempt.pk}")] = (
                "capture"
            )
        if attempt.provider == "hyperpay":
            payments.append(
                {
                    "kind": "hyperpay",
                    "status": attempt.status,
                    "amount": str(attempt.amount),
                    "currency": attempt.currency,
                    "verified_at": attempt.verified_at.isoformat() if attempt.verified_at else None,
                    "payment_revision": bool(
                        attempt.modification_request_id
                        or (
                            attempt.payment_request_id
                            and attempt.payment_request.modification_request_id
                        )
                    ),
                    "partial_amount": bool(
                        attempt.payment_request_id
                        and attempt.amount != reservation.booking_intent.payment_amount_sar
                    ),
                }
            )
    receipts = list(
        MarketingEventReceipt.objects.filter(
            event_name="purchase", object_reference_hash__in=hashes
        ).order_by("created_at", "pk")
    )
    base["purchase_receipts"] = [
        {
            "transaction_id": row.object_reference_hash,
            "scope": hashes[row.object_reference_hash],
            "status": row.status,
            "emitted_at": row.emitted_at.isoformat() if row.emitted_at else None,
        }
        for row in receipts
    ]
    if len(receipts) == 1:
        base["website_transaction_id_exact"] = receipts[0].object_reference_hash
    offline = OfflinePaymentReceipt.objects.filter(reservation=reservation).first()
    if offline:
        payments.append(
            {
                "kind": "owner_recorded_received",
                "method": offline.method,
                "amount": str(offline.amount),
                "currency": offline.currency,
                "received_at": offline.received_at.isoformat(),
                "recorded_at": offline.recorded_at.isoformat(),
            }
        )
    binding = (
        BookingAttribution.objects.filter(quote_id=reservation.booking_intent.quote_id).first()
        if reservation.booking_intent_id
        else None
    )
    base.update(
        {
            "correlation_state": "matched_existing"
            if len(receipts) == 1
            else "multiple_transactions"
            if receipts
            else "site_no_receipt",
            "source_type": reservation.source_type,
            "reservation_status": reservation.normalized_status,
            "is_test": reservation.is_test,
            "is_extension": hasattr(reservation, "stay_extension"),
            "site_hyperpay_history_present": any(a.provider == "hyperpay" for a in attempts),
            "payment_evidence": payments,
            "closure_method": binding.closure_method if binding else None,
            "attribution_status": binding.linkage if binding else "unknown",
            "attribution_revoked": bool(binding and binding.revoked_at),
            "receipt_status_semantics": (
                "prepared may still dispatch; emitted is browser acknowledgement, "
                "not Google acceptance"
            ),
        }
    )
    return base
