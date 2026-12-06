"""Site-verified paid-booking evaluation. GET/SELECT only; no payment or Ads send."""

import hashlib
import json
import re
import unicodedata
from decimal import Decimal

import phonenumbers
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import F, Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.integrations.hostaway.reservation_validators import validate_reservation_response
from apps.payments.models import OfflinePaymentReceipt, PaymentAttempt
from apps.reservations.models import Reservation

from .attribution_models import BookingAttribution
from .models import MarketingEventReceipt

RIYADH_LISTINGS = frozenset({315814, 315815, 315816, 325961, 343666})


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


PAID_BOOKING_STATUSES = frozenset(
    {"new", "modified", "confirmed", "checked_in", "completed", "checked_out"}
)


def matching_hashes(email, phone, *, phone_region=None):
    """Evaluate actual contacts privately, independently of a browser UPD cookie.

    Hash availability is not an ad_user_data consent grant. No country inferred.
    """
    email_hash = phone_hash = ""
    normalized = "".join(str(email or "").split()).lower()
    try:
        validate_email(normalized)
        local, domain = normalized.rsplit("@", 1)
        if not any(
            domain == blocked or domain.endswith("." + blocked)
            for blocked in (
                "guest.booking.com",
                "guest.airbnb.com",
                "airbnbmail.com",
            )
        ):
            if domain in {"gmail.com", "googlemail.com"}:
                local = local.split("+", 1)[0].replace(".", "")
                if not local:
                    raise ValueError("invalid_normalized_email")
                normalized = f"{local}@{domain}"
            email_hash = hashlib.sha256(normalized.encode()).hexdigest()
    except (ValidationError, ValueError):
        pass
    phone = unicodedata.normalize("NFKC", str(phone or "").strip())
    phone = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in phone)
    region = str(phone_region or "").upper()
    region = region if region in phonenumbers.SUPPORTED_REGIONS else None
    try:
        if len(phone) <= 80 and re.fullmatch(r"[+0-9\s().-]+", phone):
            compact = re.sub(r"[\s().-]", "", phone)
            if compact.startswith("00"):
                compact = "+" + compact[2:]
            # Complete calling-code-prefixed digits are international notation.
            # Short national values require the source's explicit phone region.
            if not compact.startswith(("+", "0")) and len(compact) > 10:
                try:
                    international = phonenumbers.parse("+" + compact, None)
                    if phonenumbers.is_valid_number(international):
                        compact = "+" + compact
                except phonenumbers.NumberParseException:
                    pass
            parsed = phonenumbers.parse(compact, None if compact.startswith("+") else region)
            if phonenumbers.is_valid_number(parsed):
                e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
                phone_hash = hashlib.sha256(e164.encode()).hexdigest()
    except phonenumbers.NumberParseException:
        pass
    return email_hash, phone_hash


def booking_matching_hashes(reservation, source):
    """Fallback only to contact fields on this identity-verified Hostaway booking."""
    intent = reservation.booking_intent if reservation else None
    candidates = []
    if intent:
        candidates.append((intent.guest_email, intent.guest_phone, intent.guest_country_code))
    candidates.append((source.get("guestEmail"), source.get("phone"), source.get("guestCountry")))
    email_hash = phone_hash = ""
    for email, phone, region in candidates:
        email_value, phone_value = matching_hashes(email, phone, phone_region=region)
        email_hash = email_hash or email_value
        phone_hash = phone_hash or phone_value
    return email_hash, phone_hash


def _time_valid(value):
    return bool(value and timezone.is_aware(value) and value <= timezone.now())


def _order_for(reservation, attempt):
    """Mirror the current sender identity selection without receipt_for/creation."""
    from .hostaway_purchase_identity import pinned_order

    if pinned := pinned_order(reservation):
        return pinned
    original = MarketingEventReceipt.reference_hmac(reservation.public_reference)
    existing = list(
        MarketingEventReceipt.objects.filter(
            event_name="purchase",
            object_reference_hash=original,
        )
    )
    identity = original
    if attempt.payment_request_id and not existing:
        identity = MarketingEventReceipt.reference_hmac(f"payment-link-capture:{attempt.pk}")
    return identity


def evaluate_site_purchase(reservation, hostaway_document, charges, *, previous=None, lock=False):
    """Normalize one original booking; caller may hold local rows during final commit."""
    snapshot = validate_reservation_response(hostaway_document)
    if snapshot.reservation_id != reservation.hostaway_reservation_id:
        raise ValueError("source_identity_mismatch")
    source = hostaway_document["result"]
    key = salted_hmac(
        "ads-hostaway-private-source.v1", str(snapshot.reservation_id), algorithm="sha256"
    ).hexdigest()
    row = {
        "reservation": reservation,
        "source_record_id": key,
        "order_id": "",
        "record_state": "withheld",
        "conversion_time": None,
        "conversion_value": None,
        "currency_code": "",
        "email_sha256": "",
        "phone_sha256": "",
        "ad_user_data": "unknown",
        "ad_personalisation": "unknown",
        "payment_basis": "",
        "financial_verified": False,
    }
    reasons = []
    local_listing = reservation.hostaway_listing_map_id or (
        reservation.property.hostaway_listing_map_id if reservation.property_id else None
    )
    if snapshot.listing_map_id not in RIYADH_LISTINGS or snapshot.listing_map_id != local_listing:
        reasons.append("listing_identity_mismatch")
    if (
        reservation.normalized_status not in Reservation.ACTIVE_STATUSES
        or snapshot.status.casefold() not in PAID_BOOKING_STATUSES
    ):
        reasons.append("reservation_not_active")
    if reservation.source_type not in {"direct_website", "hostaway_manual"}:
        reasons.append("origin_not_verified")
    if reservation.is_test:
        reasons.append("test_booking")
    if hasattr(reservation, "stay_extension") or snapshot.extension_reference:
        reasons.append("extension_not_new_booking")
    if snapshot.check_in != reservation.check_in or snapshot.check_out != reservation.check_out:
        reasons.append("stay_revision_mismatch")
    if snapshot.currency != reservation.currency or snapshot.total_price != reservation.total_price:
        reasons.append("booking_value_mismatch")
    if any(str(c.get("reservationId")) != str(snapshot.reservation_id) for c in charges):
        raise ValueError("charge_identity_mismatch")
    if any(
        str(c.get("type", "")).lower() == "refund" or "refund" in str(c.get("status", "")).lower()
        for c in charges
    ):
        reasons.append("refund_observed")
    if reservation.refund_obligations.exclude(status="cancelled").exists():
        reasons.append("refund_obligation")
    if (
        reservation.modification_requests.filter(status="completed")
        .filter(Q(new_total__isnull=False) & ~Q(new_total=F("old_total")))
        .exists()
    ):
        reasons.append("modified_original_requires_review")

    intent = reservation.booking_intent
    if intent and (
        intent.total_price != reservation.total_price or intent.currency != reservation.currency
    ):
        reasons.append("financial_booking_revision")
    attempt_query = PaymentAttempt.objects.filter(booking_intent_id=reservation.booking_intent_id)
    if lock:
        attempt_query = attempt_query.select_for_update(of=("self",))
    attempts = list(attempt_query.select_related("payment_request")) if intent else []
    offline_query = OfflinePaymentReceipt.objects.filter(reservation=reservation)
    if lock:
        offline_query = offline_query.select_for_update()
    offline = offline_query.first()
    paid = [a for a in attempts if a.provider == "hyperpay" and a.status == "succeeded"]
    if any(
        a.status in {"unknown", "pending", "review", "refunded", "partially_refunded"}
        for a in attempts
    ):
        reasons.append("unresolved_or_refunded_payment")
    if len(paid) == 1 and not offline:
        attempt = paid[0]
        full_amount = intent.payment_amount_sar
        if (
            settings.HYPERPAY_ENVIRONMENT != "production"
            or not attempt.provider_payment_id
            or not _time_valid(attempt.verified_at)
            or attempt.currency != "SAR"
            or full_amount is None
            or attempt.amount != full_amount
            or attempt.amount <= 0
            or attempt.modification_request_id
            or (
                not attempt.payment_request_id
                and (
                    attempt.currency != reservation.currency
                    or attempt.amount != reservation.total_price
                )
            )
            or (
                attempt.payment_request_id
                and (
                    attempt.payment_request.modification_request_id
                    or attempt.payment_request.reservation_id != reservation.pk
                    or attempt.payment_request.status != "paid"
                    or attempt.payment_request.environment != "production"
                    or attempt.payment_request.amount_sar != attempt.amount
                )
            )
        ):
            reasons.append("full_original_capture_not_verified")
        else:
            row.update(
                order_id=_order_for(reservation, attempt),
                conversion_time=attempt.verified_at,
                conversion_value=attempt.amount,
                currency_code=attempt.currency,
                payment_basis="site_hyperpay_verified_at",
            )
    elif offline and not any(a.provider == "hyperpay" for a in attempts):
        if (
            offline.amount != reservation.total_price
            or offline.currency != reservation.currency
            or not _time_valid(offline.received_at)
        ):
            reasons.append("full_offline_receipt_not_verified")
        else:
            row.update(
                order_id="ha-"
                + salted_hmac(
                    "ads-paid-original-hostaway.v1",
                    str(snapshot.reservation_id),
                    algorithm="sha256",
                ).hexdigest(),
                conversion_time=offline.received_at,
                conversion_value=offline.amount,
                currency_code=offline.currency,
                payment_basis="owner_recorded_received_at",
            )
    elif paid or offline:
        reasons.append("ambiguous_multiple_financial_sources")
    else:
        reasons.append("no_verified_site_payment")
    if row["conversion_value"] is not None and (
        not row["conversion_value"].is_finite() or row["conversion_value"] <= Decimal(0)
    ):
        reasons.append("invalid_financial_value")
    row["financial_verified"] = not reasons and bool(row["order_id"])
    known_hashes = {MarketingEventReceipt.reference_hmac(reservation.public_reference)}
    known_hashes.update(
        MarketingEventReceipt.reference_hmac(f"payment-link-capture:{a.pk}")
        for a in attempts
        if a.payment_request_id
    )
    existing_ids = set(
        MarketingEventReceipt.objects.filter(
            event_name="purchase", object_reference_hash__in=known_hashes
        ).values_list("object_reference_hash", flat=True)
    )
    if len(existing_ids) > 1 or (existing_ids and row["order_id"] not in existing_ids):
        reasons.append("multiple_or_conflicting_transactions")
        row["financial_verified"] = False

    # Read and normalize contacts even when the older UI never stored UPD choice.
    row["email_sha256"], row["phone_sha256"] = booking_matching_hashes(reservation, source)
    if not row["email_sha256"] and not row["phone_sha256"]:
        reasons.append("matching_contact_missing")
    # Existing marketing_consent covers marketing contact, not an invented Ads
    # grant. No persisted ad_user_data evidence exists in the current source.
    if (
        intent
        and BookingAttribution.objects.filter(
            quote_id=intent.quote_id, revoked_at__isnull=False
        ).exists()
    ):
        row["ad_user_data"] = "denied"
        reasons.append("attribution_revoked")
    if not reasons and row["financial_verified"]:
        # A private purchase candidate is not an upload/consent assertion. Unknown
        # consent stays unknown for03's final Data Manager mapping/release review.
        row["record_state"] = "purchase"
    return finish_candidate(row, reasons, previous)


def finish_candidate(row, reasons, previous):
    if previous and previous.record_state in {
        "purchase",
        "restatement_pending",
        "retraction_pending",
    }:
        if previous.record_state in {"restatement_pending", "retraction_pending"}:
            row.update(
                record_state=previous.record_state,
                order_id=previous.order_id,
                conversion_time=previous.conversion_time,
            )
            reasons.append("adjustment_review_pending")
        elif any(
            r in reasons
            for r in (
                "reservation_not_active",
                "refund_observed",
                "refund_obligation",
                "test_booking",
                "unresolved_or_refunded_payment",
                "attribution_revoked",
                "origin_not_verified",
                "listing_identity_mismatch",
                "extension_not_new_booking",
            )
        ):
            row.update(
                record_state="retraction_pending",
                order_id=previous.order_id,
                conversion_time=previous.conversion_time,
            )
        elif any(
            reason in reasons
            for reason in (
                "financial_booking_revision",
                "booking_value_mismatch",
                "stay_revision_mismatch",
                "modified_original_requires_review",
                "ambiguous_multiple_financial_sources",
            )
        ) or (
            previous.order_id != row["order_id"]
            or previous.conversion_value != row["conversion_value"]
            or previous.currency_code != row["currency_code"]
        ):
            row.update(
                record_state="restatement_pending",
                order_id=previous.order_id,
                conversion_time=previous.conversion_time,
            )
    row["withheld_reasons"] = sorted(set(reasons))
    row["source_digest"] = digest(
        {k: v for k, v in row.items() if k != "reservation" and not k.startswith("_")}
    )
    return row
