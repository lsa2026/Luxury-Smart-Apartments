"""Evidence and durable staging for direct website card notifications."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.notifications.direct_message_codec import sha
from apps.payments.hyperpay.result_codes import HyperPayStatus, map_result_code
from apps.payments.models import PaymentAttempt
from apps.reservations.message_relay_models import FINANCIAL_MESSAGE_KINDS, WebsiteMessageRelay
from apps.reservations.models import (
    BookingModificationRequest,
    HostawayModificationOperation,
    HostawayReservationOperation,
    ManualBookingDraft,
    RefundObligation,
    Reservation,
    StayExtension,
)

CAPTURED, INCREASE, CANCEL_REFUND, DECREASE_REFUND = FINANCIAL_MESSAGE_KINDS
STAGED = "financial_staged"
logger = logging.getLogger(__name__)

MODIFICATION = BookingModificationRequest
OPERATION = HostawayModificationOperation
HOSTAWAY_BOOKING = HostawayReservationOperation
HYPERPAY = "hyperpay"


@dataclass(frozen=True, slots=True)
class ProvenMovement:
    kind: str
    source_id: UUID
    reservation_id: UUID
    hostaway_id: int
    provider_id: str
    occurred_at: datetime
    amount: Decimal
    currency: str

    @property
    def movement_key(self):
        # Provider identities are never put on the wire. Use the same key for
        # both refund reasons so a refund cannot be announced under two kinds.
        axis = "refund" if self.kind in (CANCEL_REFUND, DECREASE_REFUND) else "debit"
        return sha({"source": "site-financial-v1", "axis": axis, "id": self.provider_id})

    @property
    def binding(self):
        return sha(
            {
                "movement": self.movement_key,
                "kind": self.kind,
                "booking": str(self.reservation_id),
                "reference": self.hostaway_id,
                "amount": format(self.amount, ".4f"),
                "currency": self.currency,
                "occurred_at": self.occurred_at.isoformat(),
            }
        )


def _payment_is_verified(payment, *, statuses):
    return (
        payment.status in statuses
        and payment.provider == HYPERPAY
        and payment.verified_at is not None
        and payment.provider_payment_id
        and payment.provider_checkout_id
        and payment.merchant_transaction_id
        and not payment.failure_code
        and payment.provider_result_code != "000.100.112"
        and "connector test mode" not in payment.provider_result_description.casefold()
        and ".uat" not in payment.provider_checkout_id.casefold()
        and payment.currency == "SAR"
        and payment.amount > 0
        and map_result_code(payment.provider_result_code) is HyperPayStatus.SUCCESS
    )


def _direct_booking(reservation, cutoff):
    if (
        settings.HYPERPAY_ENVIRONMENT != "production"
        or reservation.source_type != Reservation.SourceType.DIRECT_WEBSITE
        or reservation.is_test
        or not reservation.hostaway_reservation_id
        or not reservation.booking_intent_id
        or reservation.booking_intent.created_at < cutoff
        or ManualBookingDraft.objects.filter(quote_id=reservation.booking_intent.quote_id).exists()
        or StayExtension.objects.filter(reservation=reservation).exists()
    ):
        return False
    return reservation.hostaway_operations.filter(
        operation_type=HOSTAWAY_BOOKING.OperationType.CREATE_RESERVATION,
        status=HOSTAWAY_BOOKING.Status.SUCCEEDED,
        hostaway_reservation_id=reservation.hostaway_reservation_id,
        completed_at__isnull=False,
    ).exists()


def _modification_verified(modification, reservation):
    return (
        modification.reservation_id == reservation.pk
        and modification.status == MODIFICATION.Status.COMPLETED
        and modification.completed_at is not None
        and modification.hostaway_operations.filter(
            status=OPERATION.Status.SUCCEEDED,
            completed_at__isnull=False,
            hostaway_reservation_id=reservation.hostaway_reservation_id,
        ).exists()
    )


def capture_evidence(attempt_id, cutoff):
    payment = (
        PaymentAttempt.objects.select_related("booking_intent", "modification_request")
        .filter(pk=attempt_id, payment_request__isnull=True, verified_at__gte=cutoff)
        .first()
    )
    if not payment or not _payment_is_verified(
        payment, statuses=(PaymentAttempt.Status.SUCCEEDED,)
    ):
        return None
    reservation = (
        Reservation.objects.select_related("booking_intent")
        .filter(booking_intent_id=payment.booking_intent_id)
        .first()
    )
    if (
        not reservation
        or reservation.normalized_status not in Reservation.ACTIVE_STATUSES
        or not reservation.confirmed_at
        or not _direct_booking(reservation, cutoff)
    ):
        return None
    # Hold conflicting captures for review, even if their provider IDs differ.
    if (
        PaymentAttempt.objects.filter(
            booking_intent_id=payment.booking_intent_id,
            modification_request_id=payment.modification_request_id,
            payment_request__isnull=True,
            provider=HYPERPAY,
            status__in=(
                PaymentAttempt.Status.SUCCEEDED,
                PaymentAttempt.Status.PARTIALLY_REFUNDED,
                PaymentAttempt.Status.REFUNDED,
            ),
        )
        .exclude(pk=payment.pk)
        .exists()
    ):
        return None
    if payment.modification_request_id:
        modification = payment.modification_request
        if (
            modification.request_type == MODIFICATION.RequestType.CANCEL_RESERVATION
            or not _modification_verified(modification, reservation)
            or modification.price_difference <= 0
            or modification.payment_amount_sar != payment.amount
        ):
            return None
        kind = INCREASE
    else:
        if payment.booking_intent.payment_amount_sar != payment.amount:
            return None
        kind = CAPTURED
    return ProvenMovement(
        kind,
        payment.pk,
        reservation.pk,
        reservation.hostaway_reservation_id,
        payment.provider_payment_id,
        payment.verified_at,
        payment.amount,
        payment.currency,
    )


def refund_provider_evidence(document, refund, payment):
    """Attest only the observed successful RF response to the bound refund request."""
    if settings.HYPERPAY_ENVIRONMENT != "production":
        return None
    result = document.get("result")
    provider_id = document.get("id")
    if (
        not isinstance(result, dict)
        or map_result_code(result.get("code")) is not HyperPayStatus.SUCCESS
        or result.get("code") == "000.100.112"
        or not isinstance(provider_id, str)
        or not provider_id.strip()
        or len(provider_id) > 100
        or provider_id == payment.provider_payment_id
        or document.get("paymentType") != "RF"
        or document.get("currency") != refund.currency
        or document.get("referencedId", payment.provider_payment_id) != payment.provider_payment_id
    ):
        return None
    try:
        amount = Decimal(str(document.get("amount")))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount != refund.amount or amount <= 0:
        return None
    return {
        "provider_id": provider_id,
        "original_payment_id": payment.provider_payment_id,
        "amount": format(amount, ".4f"),
        "currency": refund.currency,
    }


def refund_evidence(refund_id, cutoff):
    refund = (
        RefundObligation.objects.select_related(
            "reservation__booking_intent", "modification_request"
        )
        .filter(
            pk=refund_id, status=RefundObligation.Status.TRANSFERRED, transferred_at__gte=cutoff
        )
        .first()
    )
    if not refund or not refund.modification_request_id:
        return None
    reservation = refund.reservation
    change = refund.modification_request
    if not _direct_booking(reservation, cutoff) or not _modification_verified(change, reservation):
        return None
    if refund.reason == RefundObligation.Reason.CANCELLATION:
        if (
            reservation.normalized_status != Reservation.Status.CANCELLED
            or not reservation.cancelled_at
            or change.request_type != MODIFICATION.RequestType.CANCEL_RESERVATION
        ):
            return None
        kind = CANCEL_REFUND
    elif refund.reason == RefundObligation.Reason.MODIFICATION_DECREASE:
        if change.request_type == MODIFICATION.RequestType.CANCEL_RESERVATION or not (
            0 < refund.amount <= change.refund_amount
        ):
            return None
        kind = DECREASE_REFUND
    else:
        return None
    provider = (
        refund.calculation.get("hyperpay_refund") if isinstance(refund.calculation, dict) else None
    )
    proof = provider.get("verified_financial_notice") if isinstance(provider, dict) else None
    if (
        not isinstance(proof, dict)
        or provider.get("state") != "confirmed"
        or not refund.transfer_reference
        or proof.get("provider_id") != refund.transfer_reference
        or proof.get("currency") != refund.currency
        or proof.get("amount") != format(refund.amount, ".4f")
        or refund.amount <= 0
        or not proof.get("original_payment_id")
        or proof["original_payment_id"] != provider.get("original_payment_id")
    ):
        return None
    payment = PaymentAttempt.objects.filter(
        booking_intent_id=reservation.booking_intent_id,
        payment_request__isnull=True,
        provider_payment_id=proof["original_payment_id"],
        currency=refund.currency,
        amount__gte=refund.amount,
        verified_at__gte=cutoff,
    ).first()
    if not payment or not _payment_is_verified(
        payment, statuses=(PaymentAttempt.Status.PARTIALLY_REFUNDED, PaymentAttempt.Status.REFUNDED)
    ):
        return None
    return ProvenMovement(
        kind,
        refund.pk,
        reservation.pk,
        reservation.hostaway_reservation_id,
        refund.transfer_reference,
        refund.transferred_at,
        refund.amount,
        refund.currency,
    )


@transaction.atomic
def _stage(resolve, source_id, cutoff):
    # An explicit aware cutover is required even in an isolated environment.
    now = timezone.now()
    if not cutoff or timezone.is_naive(cutoff) or cutoff > now:
        return None
    proof = resolve(source_id, cutoff)
    if not proof or proof.occurred_at > now:
        return None
    relay, _ = WebsiteMessageRelay.objects.get_or_create(
        scenario="01",
        financial=True,
        source_binding_sha256=proof.movement_key,
        message_type__in=FINANCIAL_MESSAGE_KINDS,
        defaults={
            "event_id": proof.source_id,
            "stay_id": proof.reservation_id,
            "revision": proof.binding,
            "message_type": proof.kind,
            "job_sha256": proof.binding,
            "source_occurred_at": proof.occurred_at,
            "not_before": now,
            "expires_at": now + timedelta(days=1),
            "state": STAGED,
        },
    )
    if relay.job_sha256 != proof.binding or relay.event_id != proof.source_id:
        raise ValueError("financial_movement_binding_conflict")
    return relay


def stage_capture(attempt_id, cutoff):
    return _stage(capture_evidence, attempt_id, cutoff)


def stage_refund(refund_id, cutoff):
    return _stage(refund_evidence, refund_id, cutoff)


def _cutoff():
    raw = settings.WEBSITE_FINANCIAL_STAGE_START_AT
    if not raw or settings.HYPERPAY_ENVIRONMENT != "production":
        return None
    try:
        at = parse_datetime(raw)
    except ValueError:
        return None
    return at if at and timezone.is_aware(at) and at <= timezone.now() else None


def observe_booking(reservation_id):
    cutoff = _cutoff()
    if cutoff is not None:
        transaction.on_commit(lambda: _observe_booking(reservation_id, cutoff), robust=True)


def _observe_booking(reservation_id, cutoff):
    ids = PaymentAttempt.objects.filter(
        booking_intent__reservation__pk=reservation_id,
        payment_request__isnull=True,
        modification_request__isnull=True,
        provider=HYPERPAY,
        status=PaymentAttempt.Status.SUCCEEDED,
        verified_at__gte=cutoff,
    ).values_list("pk", flat=True)
    for candidate in ids:
        _stage_observation(stage_capture, candidate, cutoff)


def observe_modification(modification_id):
    cutoff = _cutoff()
    if cutoff is not None:
        transaction.on_commit(lambda: _observe_modification(modification_id, cutoff), robust=True)


def _observe_modification(modification_id, cutoff):
    captures = PaymentAttempt.objects.filter(
        modification_request_id=modification_id,
        payment_request__isnull=True,
        provider=HYPERPAY,
        status=PaymentAttempt.Status.SUCCEEDED,
        verified_at__gte=cutoff,
    ).values_list("pk", flat=True)
    refunds = RefundObligation.objects.filter(
        modification_request_id=modification_id,
        status=RefundObligation.Status.TRANSFERRED,
        transferred_at__gte=cutoff,
    ).values_list("pk", flat=True)
    for candidate in captures:
        _stage_observation(stage_capture, candidate, cutoff)
    for candidate in refunds:
        _stage_observation(stage_refund, candidate, cutoff)


def observe_refund(refund_id):
    cutoff = _cutoff()
    if cutoff is not None:
        transaction.on_commit(
            lambda: _stage_observation(stage_refund, refund_id, cutoff), robust=True
        )


def _stage_observation(stage, source_id, cutoff):
    try:
        stage(source_id, cutoff)
    except Exception:
        # A failed shadow observation cannot turn payment or refund into an error.
        # The existing financial source rows remain available for reconciliation.
        logger.error("website_financial_stage_failed operation=%s", stage.__name__)
