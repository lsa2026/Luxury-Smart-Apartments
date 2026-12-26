from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection, connections, transaction
from django.utils import timezone

from apps.notifications import direct_message_status as status
from apps.notifications import direct_message_worker as worker
from apps.notifications.direct_message_ownership import mark_new_relay
from apps.notifications.models import EmailDelivery
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests.test_direct_message_ownership import relay
from tests.test_direct_message_result import snapshot

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("targeted", [False, True])
@pytest.mark.parametrize("bounded", [False, True])
def test_parallel_worker_does_not_check_or_repeat_in_flight_submission(settings, targeted, bounded):
    if connection.vendor != "postgresql":
        pytest.skip("Requires real PostgreSQL locks and independent connections")
    settings.N8N_WEBSITE_MESSAGE_KEY = "a" * 64
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    settings.DIRECT_MESSAGE_BOUNDED_RELAY_ENABLED = bounded
    row = relay()
    if targeted:
        row.scenario, row.financial = "07", False
        row.save(update_fields=["scenario", "financial"])
    mark_new_relay(row, "morning07" if targeted else "payment_request", created=True)
    submitted, release = Event(), Event()
    operations = []

    def carrier(source, business_id, operation, **kwargs):
        operations.append(operation)
        if operation == "submit":
            submitted.set()
            assert release.wait(10)
        return snapshot(business_id=str(business_id))

    def run(exact=False):
        close_old_connections()
        try:
            return worker.forward_due(relay_id=row.pk) if exact else worker.forward_due()
        finally:
            connections.close_all()

    with (
        patch.object(worker, "current", return_value={"state": "ready"}),
        patch.object(worker.carrier, "call", side_effect=carrier),
        patch.object(status, "_publish") as publish,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        first = pool.submit(run, targeted)
        try:
            assert submitted.wait(10)
            second = pool.submit(run)
            assert second.result(timeout=10) == 0
        finally:
            release.set()
        assert first.result(timeout=10) == 1
    assert operations == ["submit"]
    saved = WebsiteMessageRelay.objects.get(pk=row.pk)
    assert saved.state == "accepted"
    assert saved.direct_transport["result"]["total_attempts"] == 1
    publish.assert_called_once_with(
        row.pk, saved.direct_transport[status.TOKEN], saved.next_status_check_at
    )


def test_parallel_status_workers_check_one_armed_relay_once(settings):
    if connection.vendor != "postgresql":
        pytest.skip("Requires real PostgreSQL locks and independent connections")
    settings.N8N_WEBSITE_MESSAGE_KEY = "a" * 64
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    row = relay()
    mark_new_relay(row, "payment_request", created=True)
    row.state = "forwarding"
    with patch.object(status, "_publish"):
        status.arm(row)
    token = row.direct_transport[status.TOKEN]
    WebsiteMessageRelay.objects.filter(pk=row.pk).update(
        next_status_check_at=timezone.now() - timedelta(seconds=1)
    )
    started, release = Event(), Event()
    calls = []

    def carrier(source, business_id, operation, **kwargs):
        calls.append(business_id)
        assert operation == "status"
        started.set()
        assert release.wait(10)
        raise TimeoutError

    def recover():
        close_old_connections()
        try:
            return status.check_once(row.pk, token)
        finally:
            connections.close_all()

    with (
        patch.object(status.carrier, "call", side_effect=carrier),
        patch("apps.notifications.services.email._dispatch_email_delivery"),
        ThreadPoolExecutor(2) as pool,
    ):
        first = pool.submit(recover)
        try:
            assert started.wait(10)
            assert pool.submit(recover).result(timeout=10) > 0
        finally:
            release.set()
        assert first.result(timeout=10) == 0
        assert recover() == 0
    assert calls == [row.pk]
    assert (
        EmailDelivery.objects.filter(idempotency_key=f"website-message-status:{row.pk}").count()
        == 1
    )


def test_locked_head_is_skipped_and_next_ready_row_is_submitted(settings):
    if connection.vendor != "postgresql":
        pytest.skip("Requires real PostgreSQL locks and independent connections")
    settings.N8N_WEBSITE_MESSAGE_KEY = "a" * 64
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    settings.DIRECT_MESSAGE_BOUNDED_RELAY_ENABLED = True
    first, other = relay(), relay()
    for row in (first, other):
        mark_new_relay(row, "payment_request", created=True)
    WebsiteMessageRelay.objects.filter(pk=first.pk).update(
        not_before=timezone.now() - timedelta(minutes=5)
    )

    def run():
        close_old_connections()
        try:
            return worker.forward_due()
        finally:
            connections.close_all()

    with (
        patch.object(worker, "current", return_value={"state": "ready"}),
        patch.object(
            worker.carrier, "call", return_value=snapshot(business_id=str(other.pk))
        ) as carrier,
        patch.object(status, "_publish"),
        ThreadPoolExecutor(1) as pool,
        transaction.atomic(),
    ):
        WebsiteMessageRelay.objects.select_for_update().get(pk=first.pk)
        assert pool.submit(run).result(timeout=10) == 1
    carrier.assert_called_once_with("payment_request", other.pk, "submit", client=None)
    first.refresh_from_db()
    assert first.state == "pending"
