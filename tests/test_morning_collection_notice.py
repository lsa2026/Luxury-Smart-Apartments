"""Real financial capture/current endpoint; checkout never reopens admission."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection
from django.test import TestCase
from django.utils import timezone

from apps.payments.morning_models import MorningPaymentAttempt
from apps.reservations import morning07_payments as payments
from apps.reservations import morning_immediate_payment as immediate
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests import test_direct_morning_current as current_tests
from tests import test_s07_resources_v2 as resource_tests

marked, linked, isolated, flags = (
    resource_tests.marked,
    resource_tests.linked,
    resource_tests.isolated,
    resource_tests.flags,
)
source = resource_tests.source
pytestmark = pytest.mark.django_db


def proof(stay, at, *, amount=None, status="succeeded", provider_id="synthetic-payment"):
    return MorningPaymentAttempt.objects.create(
        stay=stay,
        merchant_transaction_id="synthetic-" + str(stay.pk),
        amount=amount or stay.amount_sar,
        currency="SAR",
        status=status,
        verified_at=at,
        provider_payment_id=provider_id,
    )


@pytest.mark.parametrize("late", [False, True])
def test_actual_capture_commits_one_independent_notice_and_authenticated_current(
    source, settings, late
):
    stay = source
    original_revision = stay.communication_revision
    original_event = stay.latest_communication_event()
    at = stay.ends_at + timedelta(hours=2) if late else timezone.now()
    proof(stay, at)
    current_tests.enable(settings)
    with (
        patch("django.utils.timezone.now", return_value=at),
        patch("apps.reservations.tasks.send_morning_payment_link_now.delay") as queue,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        stay.paid_at, stay.status = at, "review" if late else "paid"
        stay.save(update_fields=["paid_at", "status", "updated_at"])
        first = stay.payment_events.get()
        assert payments.capture_payment(stay.pk).pk == first.pk
    queue.assert_called_once()
    row = WebsiteMessageRelay.objects.get(stay_id=stay.pk, message_type="payment_success")
    assert str(row.pk) == queue.call_args.args[0]
    assert row.expires_at == at + timedelta(days=15)
    assert row.not_before == first.created_at
    assert stay.payment_events.count() == 1
    assert payments.current(first)
    assert bool(payments.verified_facts(stay, allow_ended=True)) is not late
    with patch("django.utils.timezone.now", return_value=at):
        response = current_tests.read(row)
    assert response.status_code == 200
    value = response.json()
    assert value["state"] == "ready", value
    facts = value["facts"]
    assert facts["financial_conditions_verified"] is True
    assert facts["domain_authorized"] is True
    assert facts["source_independent_message_eligible"] is True
    assert facts["source_snapshot"]["status"] == original_event.payload["status"]
    assert facts["expires_at"] == row.expires_at.isoformat()
    if late:
        stay.refresh_from_db()
        assert stay.status == "review" and stay.communication_revision == original_revision
        assert stay.latest_communication_event().pk == original_event.pk
    with (
        patch("apps.reservations.morning07_source_update.forward_direct_due") as projection,
        patch("apps.notifications.direct_message_worker.forward_due", return_value=1) as send,
    ):
        assert immediate.deliver(row.pk) == 1
    projection.assert_called_once_with(client=None, stay_id=row.stay_id)
    send.assert_called_once_with(client=None, relay_id=row.pk)


@pytest.mark.parametrize("bad", ["unpaid", "amount", "pending", "provider", "cancelled"])
def test_late_notice_requires_actual_matching_collection_and_identity(source, bad):
    stay = source
    at = stay.ends_at + timedelta(hours=2)
    if bad != "unpaid":
        proof(
            stay,
            at,
            amount=stay.amount_sar + 1 if bad == "amount" else None,
            status="pending" if bad == "pending" else "succeeded",
            provider_id=None if bad == "provider" else "synthetic-payment",
        )
    type(stay).objects.filter(pk=stay.pk).update(
        status="cancelled" if bad == "cancelled" else "review",
        paid_at=at,
    )
    with patch("django.utils.timezone.now", return_value=at):
        assert payments.capture_payment(stay.pk) is None
    assert not stay.payment_events.exists()
    assert not WebsiteMessageRelay.objects.filter(
        stay_id=stay.pk, message_type="payment_success"
    ).exists()


def test_existing_payment_event_keeps_original_admission_and_window(source):
    stay = source
    event = resource_tests.pay(stay)
    event.payload.pop("collection_notice_version")
    event.save(update_fields=["payload"])
    assert payments.notice_expires_at(event) == stay.ends_at
    type(stay).objects.filter(pk=stay.pk).update(status="review")
    event.stay.refresh_from_db()
    assert not payments.current(event)
    assert payments.capture_payment(stay.pk).pk == event.pk
    assert stay.payment_events.count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_collection_capture_keeps_one_resource_and_wake(source, settings):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks and independent connections")
    stay = source
    at = timezone.now()
    proof(stay, at)
    type(stay).objects.filter(pk=stay.pk).update(status="review", paid_at=at)
    current_tests.enable(settings)

    def capture():
        close_old_connections()
        try:
            return payments.capture_payment(stay.pk).pk
        finally:
            close_old_connections()

    with (
        patch("apps.reservations.tasks.send_morning_payment_link_now.delay") as queue,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        ids = list(pool.map(lambda _: capture(), range(2)))
    assert ids[0] == ids[1]
    assert stay.payment_events.count() == 1
    assert (
        WebsiteMessageRelay.objects.filter(stay_id=stay.pk, message_type="payment_success").count()
        == 1
    )
    queue.assert_called_once()
