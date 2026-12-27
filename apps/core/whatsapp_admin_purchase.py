"""Proof for the forward-only, exclusively owned WhatsApp Ads purchase route."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from apps.payments.models import PaymentAttempt
from apps.payments.purchase_receipts import eligible
from apps.reservations.manual_bookings import _manual_intent_idempotency_key
from apps.reservations.models import ManualBookingDraft, Reservation

from . import whatsapp_ad_click as click
from .booking_register_payload import site_alias
from .hostaway_purchase_identity import in_scope, stored_pin
from .models import MarketingEventReceipt
from .paid_feed_models import PaidPurchaseIdentity
from .paid_source_identity import canonical_purchase_fence
from .site_business_facts import financial_facts

POLICY = "ADS03-WHATSAPP-CLICK-PURCHASE-20261227-001"


@dataclass(frozen=True, kw_only=True)
class AdminPurchaseClick(click.PurchaseClick):
    hostaway_alias: str
    payment_evidence_ref: str

    @sensitive_variables()
    def receiver_payload(self, *, revision):
        return dict(
            super().receiver_payload(revision=revision),
            hostaway_alias=self.hostaway_alias,
            delivery_owner="route2",
            payment_basis="site_verified",
            payment_evidence_ref=self.payment_evidence_ref,
        )


@sensitive_variables()
def admin_purchase(reservation, *, starts_at):
    """Read the immutable owner and financial/click proofs, with no measurement writes."""
    now = timezone.now()
    window = settings.ADS_WHATSAPP_CLICK_PURCHASE_WINDOW_DAYS
    if (
        not settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED
        or not click.capture_enabled()
        or not 1 <= window <= 30
        or not timezone.is_aware(starts_at)
        or reservation.is_test
        or not reservation.hostaway_reservation_id
        or not reservation.booking_intent_id
        or reservation.normalized_status not in Reservation.ACTIVE_STATUSES
        or not in_scope(reservation)
        or hasattr(reservation, "stay_extension")
    ):
        return None
    intent = reservation.booking_intent
    draft = ManualBookingDraft.objects.filter(
        quote_id=intent.quote_id,
        property_id=reservation.property_id,
        status=ManualBookingDraft.Status.BOOKED_AWAITING_PAYMENT,
        sama_request_id__isnull=True,
        created_by_id__isnull=False,
        created_at__gte=starts_at,
    ).first()
    if (
        draft is None
        or intent.quote.created_at < starts_at
        or intent.idempotency_key != _manual_intent_idempotency_key(draft)
    ):
        return None

    with canonical_purchase_fence(reservation.hostaway_reservation_id) as hostaway_alias:
        pin = stored_pin(reservation)
        if not pin or pin["site_alias"] != site_alias(reservation.pk):
            return None
        order = pin["order_id"]
        if not PaidPurchaseIdentity.objects.filter(
            pk=hostaway_alias,
            order_id=order,
            owner="feed",
            policy_reference=POLICY,
            source_basis="site_verified",
            created_at__gte=starts_at,
        ).exists():
            return None
        browser_receipt_exists = MarketingEventReceipt.objects.filter(
            event_name="purchase",
            object_reference_hash__in=[
                order,
                MarketingEventReceipt.reference_hmac(reservation.public_reference),
            ],
        ).exists()
        if browser_receipt_exists:
            return None

        evidence = click.current_click(reservation, now=now)
        if evidence is None or evidence.booking.closure_method != "admin_whatsapp":
            return None
        attempts = list(
            PaymentAttempt.objects.filter(
                booking_intent_id=intent.pk, status=PaymentAttempt.Status.SUCCEEDED
            ).select_related("payment_request")[:2]
        )
        if len(attempts) != 1:
            return None
        attempt = attempts[0]
        if (
            not attempt.payment_request_id
            or attempt.modification_request_id
            or attempt.payment_request.modification_request_id
            or attempt.payment_request.reservation_id != reservation.pk
            or not eligible(attempt)
            or not starts_at <= attempt.verified_at <= now
            or not evidence.booking.handoff.created_at <= attempt.verified_at
            or MarketingEventReceipt.objects.filter(
                event_name="purchase",
                object_reference_hash=MarketingEventReceipt.reference_hmac(
                    f"payment-link-capture:{attempt.pk}"
                ),
            ).exists()
        ):
            return None

        facts = financial_facts(reservation, observed=now)
        if (
            facts["state"] != "verified"
            or facts["basis"] != "site_verified"
            or facts["paid_at"] != attempt.verified_at.isoformat()
            or Decimal(facts["paid_total"]) != attempt.amount
        ):
            return None
        checked = click.checked_click(evidence, window_days=window)
        if checked is None:
            return None

        raw, checked_at, expires_at = checked
        if expires_at <= checked_at + timedelta(seconds=2):
            return None
        return AdminPurchaseClick(
            site_alias=pin["site_alias"],
            order_id=order,
            paid_at=attempt.verified_at,
            value=attempt.amount,
            currency=attempt.currency,
            click_kind=evidence.kind,
            click_captured_at=evidence.captured_at,
            click_expires_at=expires_at,
            click_id=raw,
            consent_granted_at=evidence.consent_granted_at,
            consent_checked_at=checked_at,
            hostaway_alias=hostaway_alias,
            payment_evidence_ref=facts["evidence_ref"],
            consent_ref=salted_hmac(
                "whatsapp-ad-click-consent-v1",
                (
                    f"{evidence.journey_hash}:{evidence.consent_version}:"
                    f"{evidence.consent_granted_at.isoformat()}"
                ),
                algorithm="sha256",
            ).hexdigest(),
        )
