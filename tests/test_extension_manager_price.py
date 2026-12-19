"""Manager prices flow through actual booking/payment paths with synthetic providers."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from threading import Barrier
from unittest.mock import Mock

import pytest
from django.db import close_old_connections, connection
from django.urls import reverse

from apps.payments.models import PaymentAttempt, ReservationPaymentRequest
from apps.payments.payment_links import issue_request
from apps.reservations.extension_recovery import approve_reprice
from apps.reservations.manual_bookings import create_manual_booking_in_hostaway
from apps.reservations.models import BookingIntent, StayExtension
from apps.reservations.services.hostaway_booking import HostawayBookingService
from apps.reservations.stay_extension_views import ExtensionPriceForm
from tests import test_stay_extensions as extension_cases
from tests.test_extension_recovery import blocked, fresh, refresh
from tests.test_manual_booking_operations_phase61 import FakeAvailabilityService
from tests.test_stay_extensions import FakeHostaway, create_child, finalize

setup_extension = extension_cases.setup_extension
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("amount", ["0.01", "125.00", "1500.00"])
def test_manager_total_used_by_hostaway_and_payment_link(
    setup_extension, monkeypatch, linked, amount
):
    case = setup_extension
    if linked:
        blocked(case, monkeypatch)
        assert refresh(case).code == "rechecked"
    else:
        finalize(case)
    extension = fresh(case)
    draft = extension.draft
    original_ids = extension.reservation_id, draft.pk, draft.quote_id
    assert approve_reprice(
        extension.pk,
        reviewed_quote_id=draft.quote_id,
        previous_total=draft.final_total_price,
        final_total_price=Decimal(amount),
    )
    updated = fresh(case)
    assert (updated.reservation_id, updated.draft_id, updated.draft.quote_id) == original_ids
    assert updated.draft.final_total_price == Decimal(amount)
    assert updated.draft.system_total_price == Decimal("500.25")
    assert updated.draft.price_source == "manual_override"
    assert ReservationPaymentRequest.objects.count() == PaymentAttempt.objects.count() == 0
    result, provider, _ = create_child(case, monkeypatch)
    assert result.code == "created" and len(provider.posts) == 1
    assert Decimal(str(provider.posts[0]["totalPrice"])) == Decimal(amount)
    payment = issue_request(result.reservation.pk)
    assert payment.source_amount == payment.amount_sar == Decimal(amount)
    assert result.reservation.booking_intent.total_price == Decimal(amount)
    assert BookingIntent.objects.count() == 1
    assert not approve_reprice(
        extension.pk, reviewed_quote_id=draft.quote_id, final_total_price=Decimal("200.00")
    )


@pytest.mark.parametrize("recovered", [False, True])
def test_create_ui_accepts_manager_price_before_single_create(
    setup_extension, monkeypatch, recovered
):
    case = setup_extension
    if recovered:
        blocked(case, monkeypatch)
        assert refresh(case).code == "rechecked"
    else:
        finalize(case)
    extension = fresh(case)
    url = reverse("notifications:stay_extension_detail", args=[extension.pk])
    page = case.client.get(url).content.decode()
    assert 'name="final_total_price"' in page
    assert 'name="previous_total"' in page
    assert "يمكنك اعتماد سعر أقل أو أعلى" in page
    provider = FakeHostaway(case)
    service = HostawayBookingService(client=provider, availability_service=case.availability)

    def ack(extension_id, **kwargs):
        StayExtension.objects.filter(pk=extension_id).update(ownership_acknowledged=True)
        return True

    monkeypatch.setattr(
        "apps.reservations.stay_extension_communications.acknowledge_ownership", ack
    )
    monkeypatch.setattr(
        "apps.reservations.stay_extension_views.create_manual_booking_in_hostaway",
        lambda **kwargs: create_manual_booking_in_hostaway(booking_service=service, **kwargs),
    )
    delivery = Mock(return_value=Mock(status="queued"))
    monkeypatch.setattr("apps.payments.payment_link_tasks.queue_delivery", delivery)
    response = case.client.post(
        url,
        {
            "action": "create",
            "confirm_independent_booking": "yes",
            "reviewed_quote_id": str(extension.draft.quote_id),
            "previous_total": str(extension.draft.final_total_price),
            "final_total_price": "123.45",
        },
    )
    assert response.status_code == 302 and len(provider.posts) == 1
    assert provider.posts[0]["totalPrice"] == 123.45
    assert ReservationPaymentRequest.objects.get().amount_sar == Decimal("123.45")
    delivery.assert_called_once()


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("unavailable_dates", "الشقة غير متاحة للتمديد في التواريخ المطلوبة"),
        ("calendar_incomplete", "تعذر التحقق من توفر الشقة للفترة المطلوبة"),
    ],
)
def test_create_ui_identifies_availability_loss_before_any_provider_post(
    setup_extension, monkeypatch, reason, message
):
    case = setup_extension
    finalize(case)
    extension = fresh(case)
    provider = FakeHostaway(case)
    availability = replace(case.available, is_available=False, reason_code=reason, quote=None)
    service = HostawayBookingService(
        client=provider, availability_service=FakeAvailabilityService(availability)
    )
    monkeypatch.setattr(
        "apps.reservations.stay_extension_views.create_manual_booking_in_hostaway",
        lambda **kwargs: create_manual_booking_in_hostaway(booking_service=service, **kwargs),
    )
    response = case.client.post(
        reverse("notifications:stay_extension_detail", args=[extension.pk]),
        {
            "action": "create",
            "confirm_independent_booking": "yes",
            "reviewed_quote_id": str(extension.draft.quote_id),
            "previous_total": str(extension.draft.final_total_price),
            "final_total_price": f"{extension.draft.final_total_price:.2f}",
        },
    )
    assert response.status_code == 200
    assert message in response.content.decode()
    assert not provider.posts and not ReservationPaymentRequest.objects.exists()
    operation = fresh(case).reservation.hostaway_operations.get(operation_type="create_reservation")
    assert operation.attempt_count == 0 and operation.error_code == "availability_lost"


def test_stale_same_quote_price_review_cannot_overwrite_or_create(setup_extension, monkeypatch):
    case = setup_extension
    blocked(case, monkeypatch, expire=False)
    old = fresh(case)
    stale = old.reservation
    _ = stale.booking_intent
    kwargs = dict(reviewed_quote_id=old.draft.quote_id, previous_total=old.draft.final_total_price)
    assert approve_reprice(old.pk, final_total_price=Decimal("100.00"), **kwargs)
    assert not approve_reprice(old.pk, final_total_price=Decimal("200.00"), **kwargs)
    assert (
        create_manual_booking_in_hostaway(
            draft_id=old.draft_id,
            reviewed_quote_id=old.draft.quote_id,
            reviewed_total_price=old.draft.final_total_price,
        ).code
        == "quote_changed"
    )
    # Bypass only the callback to prove the final provider-admission fence too.
    monkeypatch.setattr("apps.reservations.stay_extensions.prepare_ownership", lambda *a, **k: True)
    provider = FakeHostaway(case)
    service = HostawayBookingService(client=provider, availability_service=case.availability)
    service.create_manual_reservation_before_payment(stale)
    assert provider.posts == []
    assert fresh(case).draft.final_total_price == Decimal("100.00")


@pytest.mark.parametrize("amount", ["0", "-1", "NaN", "Infinity", "1.001", "10000000000"])
def test_invalid_price_never_changes_stored_total(setup_extension, amount):
    case = setup_extension
    finalize(case)
    extension = fresh(case)
    values = {
        "reviewed_quote_id": str(extension.draft.quote_id),
        "previous_total": str(extension.draft.final_total_price),
        "final_total_price": amount,
    }
    assert not ExtensionPriceForm(values, draft=extension.draft).is_valid()
    assert not approve_reprice(extension.pk, **values)
    assert fresh(case).draft.final_total_price == extension.draft.final_total_price


def test_manual_total_can_discount_multiple_included_components(setup_extension, monkeypatch):
    case = setup_extension
    base = case.available.quote.components[0]
    case.available = replace(
        case.available,
        quote=replace(
            case.available.quote,
            components=(
                replace(base, value=Decimal("300"), total=Decimal("300")),
                replace(base, name="cleaningFee", value=Decimal("200.25"), total=Decimal("200.25")),
            ),
        ),
    )
    from tests.test_manual_booking_operations_phase61 import FakeAvailabilityService

    case.availability = FakeAvailabilityService(case.available)
    finalize(case)
    extension = fresh(case)
    assert approve_reprice(
        extension.pk,
        reviewed_quote_id=extension.draft.quote_id,
        previous_total=extension.draft.final_total_price,
        final_total_price=Decimal("1.00"),
    )
    result, provider, _ = create_child(case, monkeypatch)
    assert result.code == "created"
    fields = provider.posts[0]["financeField"]
    assert all(field["total"] >= 0 for field in fields)
    assert sum(Decimal(str(field["total"])) for field in fields) == Decimal("1.00")
    assert issue_request(result.reservation.pk).amount_sar == Decimal("1.00")


@pytest.mark.django_db(transaction=True)
def test_concurrent_reviews_of_same_displayed_total_have_one_winner(setup_extension, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("Real review locks require PostgreSQL")
    case = setup_extension
    blocked(case, monkeypatch, expire=False)
    extension = fresh(case)
    barrier = Barrier(2)

    def review(amount):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return approve_reprice(
                extension.pk,
                reviewed_quote_id=extension.draft.quote_id,
                previous_total=extension.draft.final_total_price,
                final_total_price=Decimal(amount),
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(review, ["100.00", "200.00"]))
    assert sorted(results) == [False, True]
    assert fresh(case).draft.final_total_price in {Decimal("100.00"), Decimal("200.00")}
