"""Direct recorded-paid bookings; no assertion of new acquisition for unmarked stays."""

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.integrations.hostaway.reservation_validators import validate_reservation_response
from apps.payments.models import PaymentAttempt
from apps.reservations.models import Reservation

from .hostaway_paid_reader import validate_source_envelope
from .models import MarketingEventReceipt
from .paid_source_identity import source_record_key
from .site_paid_purchase import (
    PAID_BOOKING_STATUSES,
    RIYADH_LISTINGS,
    booking_matching_hashes,
    evaluate_site_purchase,
    finish_candidate,
)


def paid_record_time(value):
    """Owner-approved registration time, API UTC convention; never bank settlement."""
    if not isinstance(value, str) or len(value) < 19:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if timezone.is_naive(stamp):
            stamp = stamp.replace(tzinfo=UTC)
        return stamp if stamp <= timezone.now() else None
    except ValueError:
        return None


def paid_charge_summary(charges, currency):
    """Distinct paid charge parents, not parent-plus-transaction double counting."""
    paid = [c for c in charges if c.get("type") == "charge" and c.get("status") == "paid"]
    issues, amounts, timestamps, refunded = [], [], [], []
    if len({str(c.get("id")) for c in charges}) != len(charges):
        raise ValueError("charge_collection_incomplete")
    for charge in charges:
        is_refund = charge.get("type") == "refund" or "refund" in str(charge.get("status", ""))
        if is_refund:
            issues.append("refund_observed")
        elif charge.get("status") not in {"paid", "failed", "cancelled", "canceled", "expired"}:
            issues.append("full_original_capture_not_verified")
        if charge not in paid and not is_refund:
            continue
        try:
            amount = Decimal(str(charge.get("amount")))
            if not amount.is_finite() or (not is_refund and amount <= 0):
                raise ValueError
            if str(charge.get("currency", "")).upper() != currency.upper():
                raise ValueError
            (refunded if is_refund else amounts).append(abs(amount))
        except (InvalidOperation, ValueError):
            issues.append("full_original_capture_not_verified")
        if charge in paid:
            stamp = paid_record_time(charge.get("chargeDate"))
            if stamp is None:
                issues.append("paid_record_time_missing")
            else:
                timestamps.append(stamp)
    if not paid:
        issues.append("full_original_capture_not_verified")
    return {
        "paid_total": sum(amounts, Decimal(0)) if len(amounts) == len(paid) and paid else None,
        "refunded_total": sum(refunded, Decimal(0))
        if "full_original_capture_not_verified" not in issues
        else None,
        "paid_at": max(timestamps) if len(timestamps) == len(paid) and paid else None,
        "issues": sorted(set(issues)),
    }


def financial_document_error(source):
    try:
        amount = Decimal(str(source.get("totalPrice")))
        if (
            not amount.is_finite()
            or amount < 0
            or amount > Decimal("9999999999.9999")
            or amount != amount.quantize(Decimal("0.0001"))
        ):
            return "invalid_source_financial_value"
    except (InvalidOperation, TypeError, ValueError):
        return "invalid_source_financial_value"
    currency = source.get("currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency.strip()):
        return "invalid_source_currency"
    return ""


def evaluate_source_record(identity, document, charges, *, reservation=None, previous=None):
    source = validate_source_envelope(document, identity)
    if reservation and reservation.hostaway_reservation_id != identity:
        raise ValueError("source_identity_mismatch")
    if any(str(c.get("reservationId")) != str(identity) for c in charges):
        raise ValueError("charge_identity_mismatch")
    error = financial_document_error(source)
    if not error:
        row = evaluate_paid_booking(document, charges, reservation=reservation, previous=previous)
    else:
        # No invented total/currency/date and no weakening of the normal DTO.
        row = {
            "reservation": reservation,
            "hostaway_reservation_id": identity,
            "_hostaway_id": identity,
            "_identity_owner": "feed",
            "_retain_order_id": bool(previous and previous.order_id),
            "source_record_id": source_record_key(identity),
            "order_id": previous.order_id if previous else "",
            "record_state": "withheld",
            "conversion_time": None,
            "conversion_value": None,
            "currency_code": "",
            "email_sha256": "",
            "phone_sha256": "",
            "ad_user_data": "unknown",
            "ad_personalisation": "unknown",
            "payment_basis": "hostaway_invalid_financial",
            "financial_verified": False,
        }
        row["email_sha256"], row["phone_sha256"] = booking_matching_hashes(reservation, source)
        reasons = [error]
        if str(source.get("channelId")) != "2000":
            reasons.append("origin_not_verified")
        if source.get("isTest") in (True, 1, "1") or (reservation and reservation.is_test):
            reasons.append("test_booking")
        if str(source.get("status", "")).casefold() not in PAID_BOOKING_STATUSES:
            reasons.append("reservation_not_active")
        if any(
            c.get("type") == "refund" or "refund" in str(c.get("status", "")).lower()
            for c in charges
        ):
            reasons.append("refund_observed")
        if reservation and reservation.refund_obligations.exclude(status="cancelled").exists():
            reasons.append("refund_obligation")
        row = finish_candidate(row, reasons, previous)
    # Audit classification only; neither grants authority nor asserts new origin.
    row["_direct_hostaway_only"] = reservation is None and str(source.get("channelId")) == "2000"
    row["_financial_value_valid"] = error != "invalid_source_financial_value"
    row["_currency_valid"] = bool(
        isinstance(source.get("currency"), str)
        and re.fullmatch(r"[A-Za-z]{3}", source["currency"].strip())
    )
    return row


def evaluate_paid_booking(document, charges, *, reservation=None, previous=None):
    snapshot = validate_reservation_response(document)
    source = document["result"]
    identity = snapshot.reservation_id
    if reservation and reservation.hostaway_reservation_id != identity:
        raise ValueError("source_identity_mismatch")
    if reservation and reservation.source_type == "direct_website":
        from .website_paid_purchase import evaluate_website_purchase

        return evaluate_website_purchase(reservation, document, charges, previous=previous)
    # A known card capture/unknown/refund always retains the existing Site rule.
    # Hostaway's paid summary must never turn an unresolved card into a purchase.
    attempts = (
        list(PaymentAttempt.objects.filter(booking_intent_id=reservation.booking_intent_id))
        if reservation and reservation.booking_intent_id
        else []
    )
    if any(a.status not in {"failed", "cancelled", "expired"} for a in attempts):
        row = evaluate_site_purchase(reservation, document, charges, previous=previous)
        row.update(
            _hostaway_id=identity, hostaway_reservation_id=identity, _identity_owner="website"
        )
        reasons = list(row["withheld_reasons"])
        if source.get("isTest") in (True, 1, "1"):
            reasons.append("test_booking")
        if snapshot.channel_id != 2000:
            reasons.append("origin_not_verified")
        if reasons:
            row["financial_verified"] = False
            if row["record_state"] == "purchase":
                row["record_state"] = "withheld"
            return finish_candidate(row, reasons, previous)
        return row
    row = {
        "reservation": reservation,
        "hostaway_reservation_id": identity,
        "_hostaway_id": identity,
        "_identity_owner": "feed",
        "source_record_id": source_record_key(identity),
        "order_id": "ha-"
        + salted_hmac(
            "ads-paid-original-hostaway.v1", str(identity), algorithm="sha256"
        ).hexdigest(),
        "record_state": "withheld",
        "conversion_time": None,
        "conversion_value": None,
        "currency_code": "",
        "email_sha256": "",
        "phone_sha256": "",
        "ad_user_data": "unknown",
        "ad_personalisation": "unknown",
        "payment_basis": "hostaway_paid_record_utc",
        "financial_verified": False,
    }
    reasons = []
    if snapshot.listing_map_id not in RIYADH_LISTINGS:
        reasons.append("listing_identity_mismatch")
    if snapshot.status.casefold() not in PAID_BOOKING_STATUSES or (
        reservation and reservation.normalized_status not in Reservation.ACTIVE_STATUSES
    ):
        reasons.append("reservation_not_active")
    # Hostaway channel2000 represents the direct/admin source union, not a
    # claimed website campaign. OTA/unknown origins never enter this cohort.
    if snapshot.channel_id != 2000 or (
        reservation and reservation.source_type not in {"direct_website", "hostaway_manual"}
    ):
        reasons.append("origin_not_verified")
    if (reservation and reservation.is_test) or source.get("isTest") in (True, 1, "1"):
        reasons.append("test_booking")
    if snapshot.extension_reference or (reservation and hasattr(reservation, "stay_extension")):
        reasons.append("extension_not_new_booking")
    if reservation:
        listing = reservation.hostaway_listing_map_id or (
            reservation.property.hostaway_listing_map_id if reservation.property_id else None
        )
        if listing != snapshot.listing_map_id:
            reasons.append("listing_identity_mismatch")
        if (
            reservation.total_price != snapshot.total_price
            or reservation.currency != snapshot.currency
        ):
            reasons.append("booking_value_mismatch")
        if reservation.check_in != snapshot.check_in or reservation.check_out != snapshot.check_out:
            reasons.append("stay_revision_mismatch")
        if reservation.refund_obligations.exclude(status="cancelled").exists():
            reasons.append("refund_obligation")
    if any(str(c.get("reservationId")) != str(identity) for c in charges):
        raise ValueError("charge_identity_mismatch")
    if any(
        str(c.get("type", "")).casefold() == "refund"
        or "refund" in str(c.get("status", "")).casefold()
        for c in charges
    ):
        reasons.append("refund_observed")
    payment = paid_charge_summary(charges, snapshot.currency)
    reasons.extend(payment["issues"])
    if payment["paid_total"] != snapshot.total_price:
        reasons.append("full_original_capture_not_verified")
    if payment["paid_at"]:
        row.update(
            conversion_time=payment["paid_at"],
            conversion_value=snapshot.total_price,
            currency_code=snapshot.currency,
        )
    if reservation:
        known = {MarketingEventReceipt.reference_hmac(reservation.public_reference)}
        known.update(
            MarketingEventReceipt.reference_hmac(f"payment-link-capture:{a.pk}")
            for a in attempts
            if a.payment_request_id
        )
        receipts = set(
            MarketingEventReceipt.objects.filter(
                event_name="purchase", object_reference_hash__in=known
            ).values_list("object_reference_hash", flat=True)
        )
        if len(receipts) == 1:
            row["order_id"] = receipts.pop()
            row["_identity_owner"] = "website"
        elif len(receipts) > 1:
            reasons.append("multiple_or_conflicting_transactions")
    row["financial_verified"] = not reasons
    intent = reservation.booking_intent if reservation else None
    row["email_sha256"], row["phone_sha256"] = booking_matching_hashes(reservation, source)
    if not row["email_sha256"] and not row["phone_sha256"]:
        reasons.append("matching_contact_missing")
    if intent:
        from .attribution_models import BookingAttribution

        if BookingAttribution.objects.filter(
            quote_id=intent.quote_id, revoked_at__isnull=False
        ).exists():
            row["ad_user_data"] = "denied"
            reasons.append("attribution_revoked")
    if not reasons:
        row["record_state"] = "purchase"
    return finish_candidate(row, reasons, previous)


def apply_release_policy(row, control):
    """Independent signals, only from the private explicitly approved control."""
    if control.data_use_authority_ref:
        for field in ("ad_user_data", "ad_personalisation"):
            if row[field] != "denied":
                row[field] = getattr(control, field)
    if row["ad_user_data"] == "denied":
        if row["record_state"] == "purchase":
            from .paid_feed_models import PaidPurchaseIdentity

            row["record_state"] = (
                "retraction_pending"
                if PaidPurchaseIdentity.objects.filter(pk=row["source_record_id"]).exists()
                else "withheld"
            )
        row["withheld_reasons"] = sorted(set(row["withheld_reasons"] + ["data_use_denied"]))
