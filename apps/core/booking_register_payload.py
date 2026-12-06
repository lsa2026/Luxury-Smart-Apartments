"""Minimal private register records; no booking creation or Google dispatch."""

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.payments.models import PaymentAttempt

from .hostaway_paid_purchase import evaluate_source_record, paid_charge_summary
from .hostaway_paid_reader import validate_source_envelope
from .models import MarketingEventReceipt
from .paid_feed_models import PaidPurchaseIdentity
from .paid_source_identity import canonical_purchase_fence, source_record_key
from .site_paid_purchase import booking_matching_hashes

MEASUREMENT_AUTHORITY = "ADS03-OWNER-MEASUREMENT-CONSENT-20261206"
SOURCE_AUTHORITY = "site01-booking-register-source-1"
REASONS = frozenset(
    "not_evaluated historical_record_only unpaid partial_payment missing_payment_time "
    "invalid_financial_value invalid_source_financial_value invalid_source_currency "
    "booking_value_mismatch stay_revision_mismatch financial_booking_revision "
    "origin_not_verified source_not_in_scope reservation_not_active cancelled "
    "test_booking test_provenance_unknown_or_test extension_not_new_booking "
    "refund_observed refund_obligation full_original_capture_not_verified "
    "full_offline_receipt_not_verified ambiguous_multiple_financial_sources "
    "no_verified_site_payment unresolved_or_refunded_payment multiple_or_conflicting_transactions "
    "matching_contact_missing attribution_revoked measurement_consent_unknown "
    "measurement_consent_denied identity_transition_requires_review publication_not_authorized "
    "adjustment_review_pending paid_record_time_missing listing_identity_mismatch "
    "source_financial_incomplete payment_revision_or_partial review_required "
    "partial_source_coverage payment_basis_unknown currency_unverified missing_order_id "
    "site_payment_environment_unverified".split()
)


def site_alias(reservation_id):
    value = str(uuid.UUID(str(reservation_id)))
    return salted_hmac("ads-site-booking-private-source.v1", value, algorithm="sha256").hexdigest()


def decimal_text(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
        if (
            not amount.is_finite()
            or amount < 0
            or amount > Decimal("99999999999999.9999")
            or amount != amount.quantize(Decimal("0.0001"))
        ):
            return None
        return format(amount, "f")
    except (InvalidOperation, ValueError):
        return None


def timestamp(value, *, observed):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if timezone.is_naive(value):
            value = value.replace(tzinfo=UTC)  # Hostaway's documented UTC convention.
    if not isinstance(value, datetime) or timezone.is_naive(value) or value > observed:
        return None
    return value.isoformat()


def booking_status(value):
    value = str(value or "").casefold()
    if value in {"new", "modified"}:
        return "active"
    if value in {"confirmed", "checked_in", "completed", "checked_out"}:
        return value
    if value in {"cancelled", "canceled"}:
        return "cancelled"
    if value in {"expired", "declined"}:
        return "expired"
    if value in {
        "pending",
        "inquiry",
        "awaiting_payment",
        "ready_for_hostaway",
        "create_pending",
        "creating",
    }:
        return "pending"
    return "unknown"


def _existing_order(local, identity, candidate):
    """Do not reserve feed ownership while the Google export remains closed."""
    if identity:
        existing = PaidPurchaseIdentity.objects.filter(pk=source_record_key(identity)).first()
        if existing:
            return existing.order_id, existing.owner, existing.policy_reference
        from .booking_register_identity import release_current_identity

        released = release_current_identity(candidate, local=local)
        if released:
            return released.order_id, released.owner, released.policy_reference
    proposed = candidate.get("order_id", "")
    if (
        local
        and proposed
        and MarketingEventReceipt.objects.filter(
            event_name="purchase", object_reference_hash=proposed
        ).exists()
    ):
        return proposed, "website", "site01-original-purchase-receipt"
    return None, "unassigned", None


def build_record(*, revision, local=None, document=None, charges=None, observed=None):
    observed = observed or timezone.now()
    source = {}
    candidate = {"withheld_reasons": ["not_evaluated"], "financial_verified": False}
    payment = {"paid_total": None, "refunded_total": None, "paid_at": None}
    identity = local.hostaway_reservation_id if local else None
    if document:
        source = document["result"]
        identity = int(source.get("id", source.get("hostawayReservationId")))
        validate_source_envelope(document, identity)
        with canonical_purchase_fence(identity):
            candidate = evaluate_source_record(identity, document, charges or [], reservation=local)
            order_id, owner, identity_authority = _existing_order(local, identity, candidate)
        payment = paid_charge_summary(charges or [], str(source.get("currency") or ""))
        total = decimal_text(source.get("totalPrice"))
        currency = str(source.get("currency") or "").upper()
        listing = int(source["listingMapId"])
        channel = int(source.get("channelId") or 0) or None
        status = booking_status(source.get("status"))
        # A verified Site capture is authoritative even before its charge mirror.
        if candidate.get("payment_basis") in {
            "site_hyperpay_verified_at",
            "owner_recorded_received_at",
        }:
            payment.update(
                paid_total=candidate.get("conversion_value"),
                paid_at=candidate.get("conversion_time"),
            )
            if candidate.get("financial_verified"):
                # The Site proof has checked all current attempts, refund
                # obligations and the complete Hostaway charge collection.
                # A missing *paid mirror* is not missing refund evidence.
                payment["refunded_total"] = Decimal(0)
    else:
        if local is None:
            raise ValueError("source_identity_mismatch")
        total, currency = decimal_text(local.total_price), local.currency.upper()
        listing = local.hostaway_listing_map_id or local.property.hostaway_listing_map_id
        channel = None
        status = booking_status(local.normalized_status)
        order_id, owner, identity_authority = None, "unassigned", None
        if local.booking_intent_id:
            captures = list(
                PaymentAttempt.objects.filter(
                    booking_intent_id=local.booking_intent_id,
                    status="succeeded",
                    provider="hyperpay",
                    verified_at__isnull=False,
                    modification_request__isnull=True,
                )
            )
            if (
                len(captures) == 1
                and settings.HYPERPAY_ENVIRONMENT == "production"
                and not local.is_test
                and (
                    not captures[0].payment_request_id
                    or captures[0].payment_request.environment == "production"
                )
            ):
                payment.update(paid_total=captures[0].amount, paid_at=captures[0].verified_at)
                candidate["payment_basis"] = "site_hyperpay_verified_at"
    reasons = set(candidate["withheld_reasons"])
    paid = decimal_text(payment["paid_total"])
    refunded = decimal_text(payment["refunded_total"])
    complete_payment = bool(
        total and Decimal(total) > 0 and paid and Decimal(paid) >= Decimal(total)
    )
    if refunded and Decimal(refunded) > 0:
        payment_state = (
            "refunded" if paid and Decimal(refunded) >= Decimal(paid) else "partially_refunded"
        )
    elif complete_payment:
        payment_state = "paid"
    elif source.get("paymentStatus") == "partially_paid":
        payment_state = "partially_paid"
    else:
        payment_state = (
            "unpaid"
            if source.get("paymentStatus") == "unpaid"
            or (local and local.normalized_status == "awaiting_payment")
            else "unknown"
        )
        if paid and total and Decimal(paid) < Decimal(total):
            # Charge rows and booking total can use different accounting bases.
            # Preserve both; their difference alone does not establish a debt.
            reasons.add("booking_value_mismatch")
    paid_at = timestamp(payment["paid_at"], observed=observed) if complete_payment else None
    basis = "unknown"
    if paid_at:
        basis = (
            "site_verified"
            if candidate.get("payment_basis") == "site_hyperpay_verified_at"
            else "site_offline_received"
            if candidate.get("payment_basis") == "owner_recorded_received_at"
            else "hostaway_paid_registration_utc"
        )
    email_hash, phone_hash = booking_matching_hashes(local, source)
    extension = "extension_not_new_booking" in reasons or bool(
        local and hasattr(local, "stay_extension")
    )
    is_test = bool((local and local.is_test) or source.get("isTest") in (True, 1, "1"))
    origin = (
        "site"
        if local and local.source_type == "direct_website"
        else "direct_admin"
        if channel == 2000 or (local and local.source_type == "hostaway_manual")
        else "ota"
        if channel
        else "unknown"
    )
    data_denied = candidate.get("ad_user_data") == "denied" or "attribution_revoked" in reasons
    if local and local.booking_intent_id:
        from .attribution_models import BookingAttribution

        data_denied = (
            data_denied
            or BookingAttribution.objects.filter(
                quote_id=local.booking_intent.quote_id, revoked_at__isnull=False
            ).exists()
        )
    if data_denied:
        reasons.add("measurement_consent_denied")
    if not order_id:
        reasons.add("missing_order_id")
    if not email_hash and not phone_hash:
        reasons.add("matching_contact_missing")
    if extension and origin != "site":
        reasons.add("extension_not_new_booking")
    if is_test:
        reasons.add("test_booking")
    financial = bool(candidate["financial_verified"])
    conversion = decimal_text(candidate.get("conversion_value"))
    payment_complete = bool(
        complete_payment
        and paid_at
        and refunded is not None
        and Decimal(refunded) == 0
        and conversion is not None
        and Decimal(conversion) == Decimal(total)
    )
    if financial and not payment_complete:
        reasons.add("source_financial_incomplete")
    eligible = bool(
        financial
        and payment_complete
        and order_id
        and not data_denied
        and (email_hash or phone_hash)
    )
    aliases = []
    if local:
        aliases.append({"system": "site01", "alias_record_id": site_alias(local.pk)})
    if identity:
        aliases.append({"system": "hostaway", "alias_record_id": source_record_key(identity)})
    for alias in aliases:
        alias.update(
            link_basis="site_hostaway_exact_join"
            if len(aliases) == 2
            else "site_record"
            if local
            else "hostaway_record",
            authority_ref=SOURCE_AUTHORITY,
            source_observed_at=observed.isoformat(),
        )
    source_key = source_record_key(identity) if identity else site_alias(local.pk)
    booking = {
        "source_record_id": source_key,
        "source_system": "site_hostaway" if local and identity else "site" if local else "hostaway",
        "order_id": order_id,
        "identity_owner": owner,
        "identity_authority_ref": identity_authority,
        "listing_map_id": int(listing),
        "channel_id": channel,
        "origin_class": origin,
        "booking_status": status,
        "payment_status": payment_state,
        "is_test": is_test,
        "is_extension": extension if local or extension else None,
        "lineage_state": "confirmed_extension" if extension else "unresolved",
        "paid_at": paid_at,
        "paid_time_basis": basis,
        "paid_time_authority_ref": SOURCE_AUTHORITY if paid_at else None,
        "booking_total": total,
        "paid_total": paid,
        "refunded_total": refunded,
        "conversion_value": decimal_text(candidate.get("conversion_value")),
        "currency_code": currency if re.fullmatch(r"[A-Z]{3}", currency) else None,
        "email_sha256": email_hash or None,
        "phone_sha256": phone_hash or None,
        "ad_user_data": "denied" if data_denied else "granted",
        "ad_user_data_authority_ref": "site01-attribution-withdrawal"
        if data_denied
        else MEASUREMENT_AUTHORITY,
        "ad_personalisation": "unknown",
        "ad_personalisation_authority_ref": None,
        "financial_verified": financial,
        "record_state": "purchase" if eligible else "withheld",
        "eligibility_status": "eligible" if eligible else "withheld" if document else "record_only",
        "eligibility_reasons": []
        if eligible
        else sorted({r if r in REASONS else "review_required" for r in reasons}),
        "source_updated_at": timestamp(
            source.get("updatedOn") if source else local.updated_at, observed=observed
        ),
        "source_observed_at": observed.isoformat(),
        "source_revision": revision,
    }
    return {"booking": booking, "aliases": aliases}


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def make_batch(records, revision):
    if not 1 <= len(records) <= 500:
        raise ValueError("register_batch_size")
    batch_id, observed = str(uuid.uuid4()), timezone.now().isoformat()
    payload = {
        "batch_id": batch_id,
        "idempotency_key": hashlib.sha256(("site01-register:" + batch_id).encode()).hexdigest(),
        "source_revision": revision,
        "listing_map_ids": sorted({r["booking"]["listing_map_id"] for r in records}),
        "observed_at": observed,
        "source_complete": True,
        "expected_count": len(records),
        "checkpoint_at": observed,
        "records": records,
    }
    payload["source_digest"] = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    if len(canonical_json(payload).encode()) > 2 * 1024 * 1024:
        raise ValueError("register_batch_size")
    return payload
