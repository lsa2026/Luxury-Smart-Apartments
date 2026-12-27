"""Advance ownership only for a new Site admin order before paid publication."""

from dataclasses import dataclass

from django.conf import settings
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.payments.models import PaymentAttempt
from apps.reservations.manual_bookings import _manual_intent_idempotency_key
from apps.reservations.models import HostawayReservationOperation, ManualBookingDraft, Reservation

from . import whatsapp_ad_click as click
from .booking_register_payload import site_alias
from .hostaway_purchase_identity import in_scope, stored_pin
from .models import MarketingEventReceipt
from .paid_feed_models import PaidPurchaseIdentity
from .paid_source_identity import canonical_purchase_fence
from .site_business_facts import financial_facts
from .whatsapp_admin_purchase import POLICY


@dataclass(frozen=True)
class AdminOrder:
    site_alias: str
    hostaway_alias: str
    order_id: str

    def claim_payload(self):
        return {
            "site_alias": self.site_alias,
            "hostaway_alias": self.hostaway_alias,
            "order_id": self.order_id,
        }


@sensitive_variables()
def prepare_before_payment(operation, *, starts_at):
    """Run after the paid-register bridge committed the initial unpaid evidence."""
    reservation = operation.reservation
    context = operation.ads_context
    window = settings.ADS_WHATSAPP_CLICK_PURCHASE_WINDOW_DAYS
    if (
        not settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED
        or not click.capture_enabled()
        or not 1 <= window <= 30
        or not timezone.is_aware(starts_at)
        or not context.get("applied_revision")
        or not context.get("last_ack_digest")
        or context.get("original_paid_at")
        or reservation.is_test
        or not reservation.hostaway_reservation_id
        or not reservation.booking_intent_id
        or not in_scope(reservation)
        or hasattr(reservation, "stay_extension")
    ):
        return None
    with canonical_purchase_fence(reservation.hostaway_reservation_id) as hostaway_alias:
        reservation = Reservation.objects.select_related("booking_intent__quote", "property").get(
            pk=reservation.pk
        )
        pin = stored_pin(reservation)
        if not pin or pin["site_alias"] != site_alias(reservation.pk):
            return None
        order = AdminOrder(pin["site_alias"], hostaway_alias, pin["order_id"])
        previous = PaidPurchaseIdentity.objects.filter(pk=hostaway_alias).first()
        if previous:
            if (
                previous.owner == "feed"
                and previous.policy_reference == POLICY
                and previous.order_id == order.order_id
                and previous.created_at >= starts_at
            ):
                return order
            return None
        if not _unpaid_admin_is_eligible(reservation, order, starts_at=starts_at, window=window):
            return None
        return order


def browser_claim_pending(reservation_id):
    """Caller holds the canonical purchase lock through receipt creation."""
    return HostawayReservationOperation.objects.filter(
        reservation_id=reservation_id,
        operation_type=HostawayReservationOperation.OperationType.BUSINESS_METADATA,
        **{"ads_context__whatsapp_purchase__claimed": False},
    ).exists()


def confirm_ownership(operation, order):
    """Freeze the same order only after the dedicated receiver commits its claim."""
    reservation = operation.reservation
    with canonical_purchase_fence(reservation.hostaway_reservation_id) as hostaway_alias:
        pin = stored_pin(reservation)
        if (
            not pin
            or order
            != AdminOrder(pin["site_alias"], hostaway_alias, pin["order_id"]).claim_payload()
        ):
            return False
        identity, _ = PaidPurchaseIdentity.objects.get_or_create(
            source_record_id=hostaway_alias,
            defaults={
                "order_id": order["order_id"],
                "owner": "feed",
                "policy_reference": POLICY,
                "source_basis": "site_verified",
            },
        )
        return (
            identity.order_id == order["order_id"]
            and identity.owner == "feed"
            and identity.policy_reference == POLICY
        )


@sensitive_variables()
def _unpaid_admin_is_eligible(reservation, order, *, starts_at, window):
    intent = reservation.booking_intent
    if (
        reservation.normalized_status != Reservation.Status.CONFIRMED
        or reservation.payment_status != "unpaid"
        or not intent
        or intent.quote.created_at < starts_at
    ):
        return False
    draft = ManualBookingDraft.objects.filter(
        quote_id=intent.quote_id,
        property_id=reservation.property_id,
        sama_request_id__isnull=True,
        created_by_id__isnull=False,
        created_at__gte=starts_at,
    ).first()
    if not draft or intent.idempotency_key != _manual_intent_idempotency_key(draft):
        return False

    if (
        PaymentAttempt.objects.filter(booking_intent_id=intent.pk)
        .exclude(
            status__in=[PaymentAttempt.Status.FAILED, PaymentAttempt.Status.EXPIRED],
        )
        .exists()
    ):
        return False
    observed = timezone.now()
    facts = financial_facts(reservation, observed=observed)
    if facts["state"] != "unknown":
        return False
    if MarketingEventReceipt.objects.filter(
        event_name="purchase",
        object_reference_hash__in=[
            order.order_id,
            MarketingEventReceipt.reference_hmac(reservation.public_reference),
        ],
    ).exists():
        return False
    evidence = click.current_click(reservation, now=observed)
    return bool(
        evidence
        and evidence.booking.closure_method == "admin_whatsapp"
        and click.checked_click(evidence, window_days=window)
    )
