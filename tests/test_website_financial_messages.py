from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from apps.payments import website_financial_messages as financial
from apps.payments.models import PaymentAttempt
from apps.reservations.message_relay_models import WebsiteMessageRelay
from apps.reservations.models import (
    BookingModificationRequest,
    HostawayModificationOperation,
    HostawayReservationOperation,
    RefundObligation,
    Reservation,
)
from apps.reservations.services.hostaway_booking import prepare_local_reservation
from tests.test_hostaway_booking_phase5 import make_intent

pytestmark = pytest.mark.django_db


@pytest.fixture
def direct_booking(settings):
    settings.HYPERPAY_ENVIRONMENT = "production"
    cutoff = timezone.now() - timedelta(minutes=1)
    intent = make_intent()
    intent.payment_amount_sar = Decimal("850")
    intent.save(update_fields=["payment_amount_sar"])
    booking = prepare_local_reservation(intent)
    booking.hostaway_reservation_id = 91000001
    booking.confirmed_at = timezone.now()
    booking.normalized_status = Reservation.Status.CONFIRMED
    booking.source_type = Reservation.SourceType.DIRECT_WEBSITE
    booking.is_test = False
    booking.save()
    return booking, cutoff


def booking_proof(booking):
    HostawayReservationOperation.objects.create(
        reservation=booking,
        operation_type="create_reservation",
        status="succeeded",
        idempotency_key=uuid4().hex,
        hostaway_reservation_id=booking.hostaway_reservation_id,
        completed_at=timezone.now(),
    )


def capture(booking, modification=None, **changes):
    defaults = {
        "booking_intent": booking.booking_intent,
        "modification_request": modification,
        "provider": "hyperpay",
        "provider_payment_id": f"synthetic-{uuid4().hex}",
        "provider_checkout_id": f"synthetic-{uuid4().hex}",
        "merchant_transaction_id": f"LSA-SYNTHETIC-{uuid4().hex}",
        "provider_result_code": "000.100.110",
        "idempotency_key": uuid4().hex,
        "amount": modification.payment_amount_sar if modification else Decimal("850"),
        "currency": "SAR",
        "status": "succeeded",
        "verified_at": timezone.now(),
    }
    return PaymentAttempt.objects.create(**(defaults | changes))


def modify(booking, *, change_type="change_dates", difference="150"):
    change = BookingModificationRequest.objects.create(
        reservation=booking,
        request_type=change_type,
        status="completed",
        old_check_in=booking.check_in,
        old_check_out=booking.check_out,
        old_guests=booking.guests,
        old_total=Decimal("850"),
        new_total=Decimal("850") + Decimal(difference),
        price_difference=Decimal(difference),
        payment_amount_sar=max(Decimal(difference), Decimal("0")),
        currency="SAR",
        idempotency_key=uuid4().hex,
        expires_at=timezone.now() + timedelta(days=1),
        completed_at=timezone.now(),
    )
    HostawayModificationOperation.objects.create(
        modification_request=change,
        operation_type="cancel_reservation"
        if change_type == "cancel_reservation"
        else "update_dates",
        status="succeeded",
        idempotency_key=uuid4().hex,
        hostaway_reservation_id=booking.hostaway_reservation_id,
        completed_at=timezone.now(),
    )
    return change


def refund_response(refund, original, **changes):
    response = {
        "id": "synthetic-refund-id",
        "paymentType": "RF",
        "currency": "SAR",
        "amount": "100",
        "referencedId": original.provider_payment_id,
        "result": {"code": "000.100.110"},
    }
    return financial.refund_provider_evidence(response | changes, refund, original)


def test_capture_waits_for_hostaway_and_only_stages_one_private_row(direct_booking):
    booking, cutoff = direct_booking
    payment = capture(booking)
    assert financial.stage_capture(payment.pk, cutoff) is None
    booking_proof(booking)
    relay = financial.stage_capture(payment.pk, cutoff)
    assert relay.message_type == financial.CAPTURED
    assert relay.state == financial.STAGED
    assert relay.direct_transport == {} and relay.request_id == ""
    assert financial.stage_capture(payment.pk, cutoff).pk == relay.pk
    assert WebsiteMessageRelay.objects.count() == 1
    assert financial.stage_capture(payment.pk, None) is None
    assert financial.stage_capture(payment.pk, timezone.now()) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "pending"},
        {"provider_payment_id": None},
        {"amount": Decimal("849")},
        {"provider_result_code": "000.100.112"},
        {"provider_checkout_id": "demo.uat"},
        {"failure_code": "amount_mismatch"},
    ],
)
def test_unverified_mismatch_and_test_attempts_are_ineligible(direct_booking, changes):
    booking, cutoff = direct_booking
    booking_proof(booking)
    assert financial.stage_capture(capture(booking, **changes).pk, cutoff) is None


def test_increase_uses_delta_and_requires_completed_modification(direct_booking):
    booking, cutoff = direct_booking
    booking_proof(booking)
    change = modify(booking)
    payment = capture(booking, change)
    BookingModificationRequest.objects.filter(pk=change.pk).update(status="processing")
    assert financial.stage_capture(payment.pk, cutoff) is None
    BookingModificationRequest.objects.filter(pk=change.pk).update(status="completed")
    assert financial.stage_capture(payment.pk, cutoff).message_type == financial.INCREASE
    proof = financial.capture_evidence(payment.pk, cutoff)
    assert (proof.amount, proof.currency, proof.hostaway_id) == (
        Decimal("150"),
        "SAR",
        booking.hostaway_reservation_id,
    )
    assert payment.payment_request_id is None


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        (RefundObligation.Reason.CANCELLATION, financial.CANCEL_REFUND),
        (RefundObligation.Reason.MODIFICATION_DECREASE, financial.DECREASE_REFUND),
    ],
)
def test_pending_manual_and_proven_partial_refunds(direct_booking, reason, kind):
    booking, cutoff = direct_booking
    booking_proof(booking)
    if reason == RefundObligation.Reason.CANCELLATION:
        booking.normalized_status = Reservation.Status.CANCELLED
        booking.cancelled_at = timezone.now()
        booking.confirmed_at = None
        booking.save()
        change = modify(booking, change_type="cancel_reservation", difference="-850")
    else:
        change = modify(booking, difference="-150")
    original = capture(booking, status="partially_refunded")
    refund = RefundObligation.objects.create(
        reservation=booking,
        modification_request=change,
        reason=reason,
        status="processing",
        amount=Decimal("100"),
        currency="SAR",
    )
    assert financial.stage_refund(refund.pk, cutoff) is None
    for mismatch in [
        {"amount": "99"},
        {"currency": "MAD"},
        {"referencedId": "wrong"},
        {"paymentType": "RV"},
        {"result": {"code": "000.200.100"}},
        {"id": ""},
    ]:
        assert refund_response(refund, original, **mismatch) is None
    refund.status = "transferred"
    refund.transferred_at = timezone.now()
    refund.transfer_reference = "synthetic-refund-id"
    refund.save()
    assert financial.stage_refund(refund.pk, cutoff) is None

    refund.calculation = {
        "hyperpay_refund": {
            "state": "confirmed",
            "original_payment_id": original.provider_payment_id,
            "verified_financial_notice": refund_response(refund, original),
        }
    }
    refund.save(update_fields=["calculation"])
    assert financial.stage_refund(refund.pk, cutoff).message_type == kind
    assert financial.refund_evidence(refund.pk, cutoff).amount == Decimal("100")


@pytest.mark.django_db(transaction=True)
def test_concurrent_capture_and_booking_relays_are_independent(direct_booking):
    if connection.vendor != "postgresql":
        pytest.skip("Exercises PostgreSQL concurrent inserts and uniqueness.")
    booking, cutoff = direct_booking
    booking_proof(booking)
    payment = capture(booking)
    barrier = Barrier(3)

    def run_capture():
        close_old_connections()
        try:
            barrier.wait(10)
            return financial.stage_capture(payment.pk, cutoff).pk
        finally:
            connection.close()

    def run_booking():
        close_old_connections()
        try:
            barrier.wait(10)
            with transaction.atomic():
                return WebsiteMessageRelay.objects.create(
                    scenario="01",
                    financial=False,
                    event_id=uuid4(),
                    stay_id=booking.pk,
                    revision="synthetic",
                    message_type="status_new",
                    job_sha256="booking" * 8,
                    source_occurred_at=timezone.now(),
                    not_before=timezone.now(),
                    expires_at=timezone.now() + timedelta(days=1),
                ).pk
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=3) as workers:
        first = workers.submit(run_capture)
        second = workers.submit(run_capture)
        legacy = workers.submit(run_booking)
        assert first.result(20) == second.result(20)
        assert legacy.result(20) != first.result(20)
    assert WebsiteMessageRelay.objects.count() == 2


def test_source_hook_is_closed_by_default_then_stages_after_commit(
    direct_booking, settings, django_capture_on_commit_callbacks
):
    booking, cutoff = direct_booking
    booking_proof(booking)
    capture(booking)
    settings.BOOKING_NOTIFICATION_EMAIL_ENABLED = False
    from apps.notifications.services.events import handle_reservation_confirmed

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        handle_reservation_confirmed(booking.pk)
    assert callbacks == []
    assert WebsiteMessageRelay.objects.count() == 0
    settings.WEBSITE_FINANCIAL_STAGE_START_AT = cutoff.isoformat()
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        handle_reservation_confirmed(booking.pk)
        assert WebsiteMessageRelay.objects.count() == 0
    assert len(callbacks) == 1
    assert WebsiteMessageRelay.objects.get().state == financial.STAGED


def test_same_provider_refund_cannot_claim_a_second_business_operation(direct_booking):
    booking, cutoff = direct_booking
    booking_proof(booking)
    change = modify(booking, difference="-150")
    original = capture(booking, status="partially_refunded")
    refund = RefundObligation.objects.create(
        reservation=booking,
        modification_request=change,
        reason=RefundObligation.Reason.MODIFICATION_DECREASE,
        status=RefundObligation.Status.TRANSFERRED,
        amount=Decimal("100"),
        currency="SAR",
        transferred_at=timezone.now(),
        transfer_reference="synthetic-refund-id",
    )
    refund.calculation = {
        "hyperpay_refund": {
            "state": "confirmed",
            "original_payment_id": original.provider_payment_id,
            "verified_financial_notice": refund_response(refund, original),
        }
    }
    refund.save(update_fields=["calculation"])
    assert financial.stage_refund(refund.pk, cutoff).pk
    refund.pk = uuid4()
    refund.public_reference = "synthetic-refund-second"
    refund.save(force_insert=True)
    with pytest.raises(ValueError, match="financial_movement_binding_conflict"):
        financial.stage_refund(refund.pk, cutoff)
    assert WebsiteMessageRelay.objects.count() == 1
