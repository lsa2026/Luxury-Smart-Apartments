"""Actual Site evidence only. No Hostaway read/write, receipt mint or dispatch."""

import hashlib
import json
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from apps.payments.models import OfflinePaymentReceipt, PaymentAttempt
from apps.reservations.models import Reservation
from apps.reservations.stay_extensions import booking_verified

from .attribution_models import BookingAttribution
from .booking_register_payload import decimal_text
from .direct_ads_business_facts import OWNER_VERSION, UNBOUND_VERSION, VERSION, validate_facts
from .hostaway_purchase_identity import in_scope, original_pin


def _digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode()
    ).hexdigest()


def _valid_time(stamp, observed):
    return bool(stamp and timezone.is_aware(stamp) and stamp <= observed)


def _card_amount(attempt, reservation):
    request = attempt.payment_request
    if (
        settings.HYPERPAY_ENVIRONMENT != "production"
        or not attempt.provider_payment_id
        or attempt.currency != "SAR"
        or attempt.amount <= 0
        or reservation.currency != "SAR"
    ):
        return None
    if request:
        if not (
            request.reservation_id == reservation.pk
            and request.environment == "production"
            and request.status == "paid"
            and request.amount_sar == attempt.amount
            and request.source_currency == reservation.currency
        ):
            return None
    elif attempt.modification_request_id:
        if attempt.modification_request.reservation_id != reservation.pk:
            return None
    elif not (
        reservation.booking_intent
        and attempt.amount == reservation.booking_intent.payment_amount_sar
    ):
        return None
    return attempt.amount


def financial_facts(reservation, *, observed):
    """Missing complete Site proof is distinct from a known financial problem.

    HA may independently prove its recorded-paid amount/time. It is never read
    here and never used to repair pending/refunded/ambiguous Site evidence.
    """
    attempts = (
        list(
            PaymentAttempt.objects.filter(
                booking_intent_id=reservation.booking_intent_id,
            )
            .select_related("payment_request", "modification_request")
            .order_by("pk")
        )
        if reservation.booking_intent_id
        else []
    )
    receipt = OfflinePaymentReceipt.objects.filter(reservation=reservation).first()
    obligations = list(
        reservation.refund_obligations.exclude(status="cancelled")
        .order_by("pk")
        .values(
            "pk",
            "status",
            "amount",
            "currency",
            "updated_at",
        )
    )
    evidence = {
        "attempts": [
            {
                "id": str(a.pk),
                "status": a.status,
                "provider": a.provider,
                "amount": str(a.amount),
                "currency": a.currency,
                "verified_at": a.verified_at,
                "provider_id_digest": _digest(a.provider_payment_id),
                "request_state": a.payment_request.status if a.payment_request_id else None,
                "request_environment": a.payment_request.environment
                if a.payment_request_id
                else None,
            }
            for a in attempts
        ],
        "receipt": {
            "id": str(receipt.pk),
            "amount": str(receipt.amount),
            "currency": receipt.currency,
            "received_at": receipt.received_at,
            "snapshot_digest": receipt.snapshot_digest,
        }
        if receipt
        else None,
        "obligations": obligations,
    }
    result = {
        "state": "unknown",
        "booking_total": decimal_text(reservation.total_price),
        "paid_total": None,
        "refunded_total": None,
        "currency": reservation.currency
        if (
            len(reservation.currency) == 3
            and reservation.currency.isascii()
            and reservation.currency.isalpha()
        )
        else None,
        "paid_at": None,
        "basis": "unknown",
        "authority_ref": "site01-business-payment-1",
        "evidence_ref": _digest(evidence),
    }
    if any(a.status in {"refunded", "partially_refunded"} for a in attempts) or any(
        o["status"] == "transferred" for o in obligations
    ):
        result["state"] = "refunded"
        return result
    if (
        obligations
        or reservation.normalized_status not in Reservation.ACTIVE_STATUSES
        or decimal_text(reservation.total_price) is None
        or reservation.total_price <= 0
        or result["currency"] is None
        or any(a.status in {"pending", "unknown", "review"} for a in attempts)
    ):
        result["state"] = "unresolved"
        return result
    cards = [a for a in attempts if a.provider == "hyperpay" and a.status == "succeeded"]
    if receipt and cards:
        result["state"] = "unresolved"
        return result
    if receipt:
        if not (
            receipt.amount == reservation.total_price
            and receipt.currency == reservation.currency
            and _valid_time(receipt.received_at, observed)
        ):
            result["state"] = "unresolved"
            return result
        result.update(
            state="verified",
            paid_total=decimal_text(receipt.amount),
            refunded_total="0",
            paid_at=receipt.received_at.isoformat(),
            basis="site_offline_received",
        )
        return result
    if cards:
        amounts = [_card_amount(a, reservation) for a in cards]
        provider_ids = [a.provider_payment_id for a in cards]
        if None in amounts or len(set(provider_ids)) != len(provider_ids):
            result["state"] = "unresolved"
            return result
        total = sum(amounts, Decimal(0))
        if total < reservation.total_price:
            # Site does not hold the complete collection. A separate complete
            # HA paid ledger can prove it; this is not a bank balance assertion.
            return result
        if total > reservation.total_price:
            result["state"] = "unresolved"
            return result
        if any(a.verified_at and not _valid_time(a.verified_at, observed) for a in cards):
            result["state"] = "unresolved"
            return result
        if any(a.verified_at is None for a in cards):
            # Known successful status without a complete verified Site time is
            # absence of complete Site evidence, not an invented payment time.
            return result
        original = [
            a
            for a in cards
            if not a.modification_request_id
            and not (a.payment_request_id and a.payment_request.modification_request_id)
        ]
        if not original:
            # A verified modification capture has no proof of the original
            # purchase time. Keep absence distinct from a payment conflict so
            # independently verified HA recorded-paid evidence can supply it.
            return result
        result.update(
            state="verified",
            paid_total=decimal_text(sum(amounts, Decimal(0))),
            refunded_total="0",
            paid_at=min(a.verified_at for a in original).isoformat(),
            basis="site_verified",
        )
    return result


def build_site_facts(reservation, *, pin=None, revision=1, observed=None):
    if not in_scope(reservation):
        raise ValueError("site_facts_identity_unbound")
    observed = observed or timezone.now()
    pin = pin or original_pin(reservation)
    extension = getattr(reservation, "stay_extension", None)
    financial = financial_facts(reservation, observed=observed)
    if not reservation.hostaway_reservation_id:
        financial.update(
            state="unresolved" if financial["state"] == "verified" else financial["state"],
            paid_total=None,
            refunded_total=None,
            paid_at=None,
            basis="unknown",
        )
    if extension and not booking_verified(extension):
        financial["state"] = "unresolved"
    denied = bool(
        reservation.booking_intent_id
        and BookingAttribution.objects.filter(
            quote_id=reservation.booking_intent.quote_id, revoked_at__isnull=False
        ).exists()
    )
    payload = {
        "contract_version": VERSION if reservation.hostaway_reservation_id else UNBOUND_VERSION,
        "hostaway_id": str(reservation.hostaway_reservation_id)
        if reservation.hostaway_reservation_id
        else None,
        "site_alias": pin["site_alias"],
        "order_id": pin["order_id"],
        "revision": revision,
        "listing_map_id": int(
            reservation.hostaway_listing_map_id or reservation.property.hostaway_listing_map_id
        ),
        "is_test": bool(reservation.is_test),
        "denied": denied,
        "extension": {
            "kind": "independent_child"
            if extension
            else "same_booking_change"
            if reservation.modification_requests.filter(status="completed").exists()
            else "none",
            "parent_hostaway_id": str(extension.previous_hostaway_reservation_id)
            if extension
            else None,
        },
        "financial": financial,
        "observed_at": observed.isoformat(),
    }
    if settings.ADS_SITE_OWNER_ACCEPTANCE_ENABLED:
        from .site_owner_acceptance import owner_attestation

        payload["contract_version"] = OWNER_VERSION
        payload["owner_attestation"] = owner_attestation(
            reservation, observed=observed, evidence_ref=financial["evidence_ref"]
        )
    return validate_facts(payload)
