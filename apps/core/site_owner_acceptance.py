"""Owner's measurement policy, kept separate from payment/receipt evidence."""

import re
from datetime import datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from apps.payments.models import OfflinePaymentReceipt, PaymentAttempt
from apps.reservations.models import Reservation

from .direct_ads_business_facts import OWNER_AUTHORITY


def owner_attestation(reservation, *, observed, evidence_ref):
    from .site_business_facts import _card_amount, _valid_time

    intent = reservation.booking_intent
    # The OneToOne native intent is provenance. Current stay dates, guest count
    # and price may legitimately differ following an approved modification.
    created = (
        reservation.created_at
        if (
            intent
            and _valid_time(intent.created_at, observed)
            and _valid_time(reservation.created_at, observed)
            and intent.created_at <= reservation.created_at
        )
        else None
    )
    blockers, recorded = set(), []
    if reservation.normalized_status in Reservation.CLOSED_STATUSES:
        blockers.add("booking_cancelled")
    elif reservation.normalized_status not in Reservation.ACTIVE_STATUSES:
        blockers.add("booking_not_created")
    if reservation.refund_obligations.exclude(status="cancelled").exists():
        blockers.add("refund_obligation")
    if not reservation.total_price.is_finite() or reservation.total_price <= 0:
        blockers.add("value_conflict")
    if not re.fullmatch(r"[A-Z]{3}", reservation.currency):
        blockers.add("currency_conflict")
    extension = getattr(reservation, "stay_extension", None)
    # The commercial child is its own reservation/value. Automation ownership,
    # old draft price/dates or unpaid state must not reintroduce a payment gate.
    if extension and (
        not reservation.hostaway_reservation_id
        or not extension.previous_hostaway_reservation_id
        or extension.previous_hostaway_reservation_id == reservation.hostaway_reservation_id
        or extension.chain.property_id != reservation.property_id
    ):
        blockers.add("extension_unverified")
    if reservation.hostaway_operations.filter(
        operation_type="create_reservation", status__in=["unknown", "in_progress"]
    ).exists():
        blockers.add("identity_conflict")
    if (
        reservation.property_id
        and reservation.hostaway_listing_map_id
        and reservation.property.hostaway_listing_map_id != reservation.hostaway_listing_map_id
    ):
        blockers.add("identity_conflict")

    attempts = (
        list(
            PaymentAttempt.objects.filter(booking_intent_id=intent.pk)
            .select_related("payment_request", "modification_request")
            .order_by("pk")
        )
        if intent
        else []
    )
    if any(a.status in {"refunded", "partially_refunded"} for a in attempts):
        blockers.add("refund_or_reversal")
    cards = [a for a in attempts if a.provider == "hyperpay" and a.status == "succeeded"]
    valid_amounts, provider_ids = [], []
    for attempt in cards:
        if attempt.currency != reservation.currency:
            blockers.add("currency_conflict")
        if not attempt.amount.is_finite() or attempt.amount <= 0:
            blockers.add("value_conflict")
        request = attempt.payment_request
        if request and (
            request.reservation_id != reservation.pk
            or request.environment != "production"
            or request.amount_sar != attempt.amount
            or request.source_currency != reservation.currency
        ):
            blockers.add("payment_evidence_conflict")
        amount = _card_amount(attempt, reservation)
        if amount is not None:
            valid_amounts.append(amount)
            provider_ids.append(attempt.provider_payment_id)
            original = not attempt.modification_request_id and not (
                request and request.modification_request_id
            )
            if original and _valid_time(attempt.verified_at, observed):
                recorded.append((attempt.verified_at, "site_verified"))
        if attempt.verified_at and not _valid_time(attempt.verified_at, observed):
            blockers.add("payment_evidence_conflict")
    if len(set(provider_ids)) != len(provider_ids):
        blockers.add("payment_evidence_conflict")
    receipt = OfflinePaymentReceipt.objects.filter(reservation=reservation).first()
    if receipt:
        if receipt.currency != reservation.currency:
            blockers.add("currency_conflict")
        if not receipt.amount.is_finite() or receipt.amount <= 0:
            blockers.add("value_conflict")
        elif receipt.currency == reservation.currency and _valid_time(
            receipt.received_at, observed
        ):
            recorded.append((receipt.received_at, "site_offline_received"))
            valid_amounts.append(receipt.amount)
        if not _valid_time(receipt.received_at, observed):
            blockers.add("payment_evidence_conflict")
    if sum(valid_amounts, Decimal(0)) > reservation.total_price:
        blockers.add("value_conflict")
    # Missing/partial collection and an unrelated pending/failed attempt alone
    # do not contradict the owner's policy, and never manufacture money.
    first = min(recorded) if recorded else None
    return {
        "authority_ref": OWNER_AUTHORITY,
        "booking_created_at": created.isoformat() if created else None,
        "booking_created_basis": "site_reservation_created_at" if created else "unknown",
        "checkin_at": datetime.combine(
            reservation.check_in, time.min, ZoneInfo("Asia/Riyadh")
        ).isoformat(),
        "checkin_precision": "date",
        "checkin_timezone": "Asia/Riyadh",
        "booking_status": reservation.normalized_status,
        "blockers": sorted(blockers),
        "payment_record": {
            "at": first[0].isoformat(),
            "basis": first[1],
            "evidence_ref": evidence_ref,
        }
        if first
        else None,
    }
