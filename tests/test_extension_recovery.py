"""Real local booking paths, synthetic providers, and production row-lock races."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest
from django.db import close_old_connections, connection
from django.urls import reverse
from django.utils import timezone

from apps.payments.models import PaymentAttempt, ReservationPaymentRequest
from apps.reservations.extension_recovery import approve_reprice, can_reprice, reprice
from apps.reservations.manual_bookings import create_manual_booking_in_hostaway
from apps.reservations.models import BookingIntent, BookingQuote, StayExtension
from apps.reservations.services.hostaway_booking import HostawayBookingService
from tests import test_stay_extensions as extension_cases
from tests.test_manual_booking_operations_phase61 import FakeAvailabilityService
from tests.test_stay_extensions import (  # noqa: F401
    FakeHostaway,
    create_child,
    finalize,
)

setup_extension = extension_cases.setup_extension
pytestmark = pytest.mark.django_db


def blocked(case, monkeypatch, *, expire=True):
    finalize(case)
    provider = FakeHostaway(case)
    service = HostawayBookingService(client=provider, availability_service=case.availability)
    monkeypatch.setattr(
        "apps.reservations.stay_extension_communications.acknowledge_ownership",
        lambda *a, **k: False,
    )
    result = create_manual_booking_in_hostaway(
        draft_id=case.extension.draft_id, booking_service=service
    )
    assert result.code == "extension_ownership_requires_review"
    assert not provider.posts
    extension = fresh(case)
    if expire:
        quote = extension.draft.quote
        quote.expires_at = timezone.now() - timedelta(minutes=1)
        quote.save(update_fields=["expires_at"])
        extension.draft.expires_at = quote.expires_at
        extension.draft.status = "expired"
        extension.draft.save(update_fields=["expires_at", "status"])
    return fresh(case), provider, service


def fresh(case):
    return StayExtension.objects.select_related(
        "chain__property", "draft__quote", "reservation__booking_intent"
    ).get(pk=case.extension.pk)


def refresh(case, **kwargs):
    return reprice(
        case.extension.pk,
        actor=case.actor,
        availability_service=kwargs.pop("availability_service", case.availability),
        source_reader=lambda *_: dict(case.raw),
        **kwargs,
    )


def test_expired_blocked_extension_reprices_same_identity_then_creates_once(
    setup_extension, monkeypatch
):
    case = setup_extension
    before, provider, _ = blocked(case, monkeypatch)
    assert can_reprice(before)
    original_quote, reservation_id = before.draft.quote_id, before.reservation_id
    intent_id = before.reservation.booking_intent_id
    op = before.reservation.hostaway_operations.get(operation_type="create_reservation")
    saved_operation = (
        op.pk,
        op.idempotency_key,
        op.request_fingerprint,
        op.status,
        op.attempt_count,
    )
    changed = replace(
        case.available, quote=replace(case.available.quote, total_price=Decimal("725.00"))
    )
    assert refresh(case, availability_service=FakeAvailabilityService(changed)).code == "rechecked"
    current = fresh(case)
    assert current.reservation_id == reservation_id
    assert current.reservation.booking_intent_id == intent_id
    assert current.draft.quote_id != original_quote
    assert BookingQuote.objects.get(pk=original_quote).status == "invalidated"
    assert current.draft.status == "quoted"
    assert current.reservation.total_price == current.draft.final_total_price == Decimal("725.00")
    op.refresh_from_db()
    assert (
        op.pk,
        op.idempotency_key,
        op.request_fingerprint,
        op.status,
        op.attempt_count,
    ) == saved_operation
    assert not current.ownership_acknowledged and not provider.posts
    assert PaymentAttempt.objects.count() == ReservationPaymentRequest.objects.count() == 0
    assert create_manual_booking_in_hostaway(draft_id=current.draft_id).code == "not_ready"
    assert not approve_reprice(current.pk, reviewed_quote_id=original_quote)
    assert approve_reprice(current.pk, reviewed_quote_id=current.draft.quote_id)
    case.available, case.availability = changed, FakeAvailabilityService(changed)
    result, provider, _ = create_child(case, monkeypatch)
    assert result.code == "created" and len(provider.posts) == 1
    assert result.reservation.pk == reservation_id
    assert result.reservation.booking_intent_id == intent_id
    op.refresh_from_db()
    assert op.attempt_count == 1 and op.idempotency_key == saved_operation[1]
    assert BookingIntent.objects.count() == 1
    assert not can_reprice(fresh(case))


@pytest.mark.parametrize(
    "mutation", ["attempted", "unknown", "in_progress", "child", "paid", "ack", "identity"]
)
def test_repricing_never_adopts_attempted_paid_or_changed_identity(
    setup_extension, monkeypatch, mutation
):
    case = setup_extension
    extension, _, _ = blocked(case, monkeypatch)
    reservation = extension.reservation
    operation = reservation.hostaway_operations.get(operation_type="create_reservation")
    if mutation == "attempted":
        operation.attempt_count = 1
        operation.save()
    elif mutation in {"unknown", "in_progress"}:
        operation.status = mutation
        operation.save()
    elif mutation == "child":
        reservation.hostaway_reservation_id = 92001
        reservation.save()
    elif mutation == "paid":
        reservation.payment_status = "paid"
        reservation.save()
    elif mutation == "ack":
        extension.ownership_acknowledged = True
        extension.save()
    else:
        reservation.hostaway_listing_map_id = 99999
        reservation.save()
    source = Mock(side_effect=AssertionError("unsafe source lookup"))
    assert (
        reprice(extension.pk, actor=case.actor, source_reader=source).code
        == "creation_requires_review"
    )
    source.assert_not_called()
    assert fresh(case).draft.quote_id == extension.draft.quote_id


def test_changed_attempt_during_availability_cannot_replace_quote(setup_extension, monkeypatch):
    case = setup_extension
    extension, _, _ = blocked(case, monkeypatch)
    operation = extension.reservation.hostaway_operations.get(operation_type="create_reservation")

    class ConcurrentAdmission:
        def check(self, request, **kwargs):
            operation.status, operation.attempt_count = "unknown", 1
            operation.save()
            return case.available

    assert (
        refresh(case, availability_service=ConcurrentAdmission()).code == "creation_requires_review"
    )
    assert fresh(case).draft.quote_id == extension.draft.quote_id


def test_old_create_snapshot_cannot_ack_or_admit_old_price(setup_extension, monkeypatch):
    case = setup_extension
    extension, provider, service = blocked(case, monkeypatch)
    stale = extension.reservation
    _ = stale.booking_intent  # Bind the quote observed by this already-running create.
    assert refresh(case).code == "rechecked"
    ack = Mock(side_effect=AssertionError("stale ownership call"))
    monkeypatch.setattr(
        "apps.reservations.stay_extension_communications.acknowledge_ownership", ack
    )
    outcome = service.create_manual_reservation_before_payment(stale)
    assert outcome.code == "extension_ownership_requires_review"
    assert provider.posts == []
    ack.assert_not_called()
    current = fresh(case)
    assert approve_reprice(current.pk, reviewed_quote_id=current.draft.quote_id)
    # Even after review of the new quote, an old create cannot claim its slot.
    outcome = service.create_manual_reservation_before_payment(stale)
    assert outcome.code == "extension_ownership_requires_review" and not provider.posts
    monkeypatch.setattr("apps.reservations.stay_extensions.prepare_ownership", lambda *a, **k: True)
    service.create_manual_reservation_before_payment(stale)
    assert not provider.posts  # Provider admission also rejects the stale snapshot.


@pytest.mark.parametrize("linked", [False, True])
def test_recheck_ui_reports_unavailable_dates_and_keeps_the_quote(
    setup_extension, monkeypatch, linked
):
    case = setup_extension
    if linked:
        blocked(case, monkeypatch)
    before = fresh(case)
    availability = FakeAvailabilityService(
        replace(case.available, is_available=False, reason_code="unavailable_dates", quote=None)
    )
    monkeypatch.setattr(
        "apps.reservations.stay_extensions.read_source", lambda *a, **k: dict(case.raw)
    )
    module = "extension_recovery" if linked else "manual_bookings"
    monkeypatch.setattr(
        f"apps.reservations.{module}.AvailabilityService", lambda: nullcontext(availability)
    )
    url = reverse("notifications:stay_extension_detail", args=[before.pk])
    response = case.client.post(url, {"action": "recheck"})
    assert response.status_code == 200
    assert "الشقة غير متاحة للتمديد في التواريخ المطلوبة" in response.content.decode()
    after = fresh(case)
    assert (after.draft.quote_id, after.reservation_id) == (
        before.draft.quote_id,
        before.reservation_id,
    )
    assert not ReservationPaymentRequest.objects.exists() and not PaymentAttempt.objects.exists()


def test_ui_refreshes_and_requires_the_reviewed_quote_without_creating(
    setup_extension, monkeypatch
):
    case = setup_extension
    extension, provider, _ = blocked(case, monkeypatch)
    url = reverse("notifications:stay_extension_detail", args=[extension.pk])
    page = case.client.get(url).content.decode()
    assert 'value="recheck"' in page and "انتهت صلاحية سعر التمديد" in page
    # The domain source reader imports the normal helper, never a caller payload.
    monkeypatch.setattr(
        "apps.reservations.stay_extensions.read_source", lambda *a, **k: dict(case.raw)
    )
    monkeypatch.setattr(
        "apps.reservations.extension_recovery.AvailabilityService",
        lambda: nullcontext(case.availability),
    )
    response = case.client.post(url, {"action": "recheck"})
    assert response.status_code == 302
    reviewed = fresh(case)
    assert reviewed.draft.status == "quoted" and not provider.posts
    page = case.client.get(url).content.decode()
    assert str(reviewed.draft.quote_id) in page
    assert "بدل السعر المعتمد سابقًا" in page
    assert (
        case.client.post(
            url, {"action": "create", "confirm_independent_booking": "yes"}
        ).status_code
        == 302
    )
    assert fresh(case).draft.status == "quoted"
    old_quote = reviewed.draft.quote_id
    assert refresh(case).code == "rechecked"
    assert not approve_reprice(extension.pk, reviewed_quote_id=old_quote)
    assert (
        create_manual_booking_in_hostaway(
            draft_id=extension.draft_id, reviewed_quote_id=old_quote
        ).code
        == "quote_changed"
    )


@pytest.mark.django_db(transaction=True)
def test_callback_sees_committed_preflight_on_separate_connection(setup_extension, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("Separate production DB sessions require PostgreSQL")
    from apps.reservations.stay_extension_communications import acknowledge_ownership

    case = setup_extension
    finalize(case)

    class Response:
        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            pass

        def json(self):
            return self.body

    class Receiver:
        def get(self, *_):
            return Response({"contract_version": 1, "build_ready": True, "receive_enabled": True})

        def post(self, _, *, json):
            def callback():
                close_old_connections()
                try:
                    observed = StayExtension.objects.select_related("chain").get(
                        pk=json["extension_id"]
                    )
                    assert observed.state == "creating"
                    assert observed.chain.revision == json["revision"]
                    assert observed.reservation_id is not None
                finally:
                    close_old_connections()

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(callback).result(timeout=10)
            return Response(
                {
                    "contract_version": 1,
                    "code": "extension_ownership_persisted",
                    "extension_id": json["extension_id"],
                    "revision": json["revision"],
                }
            )

    monkeypatch.setattr(
        "apps.reservations.stay_extension_communications.acknowledge_ownership",
        lambda extension_id, **kwargs: acknowledge_ownership(extension_id, transport=Receiver()),
    )
    provider = FakeHostaway(case)
    service = HostawayBookingService(client=provider, availability_service=case.availability)
    result = create_manual_booking_in_hostaway(
        draft_id=case.extension.draft_id, booking_service=service
    )
    assert result.code == "created" and len(provider.posts) == 1
