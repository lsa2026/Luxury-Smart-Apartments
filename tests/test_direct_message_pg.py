from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection, connections
from django.utils import timezone

from apps.notifications import direct_message_worker as worker
from apps.notifications.direct_message_ownership import mark_new_relay
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests.test_direct_message_ownership import relay
from tests.test_direct_message_result import snapshot

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("targeted", [False, True])
def test_parallel_worker_does_not_check_or_repeat_in_flight_submission(settings, targeted):
    if connection.vendor != "postgresql":
        pytest.skip("Requires real PostgreSQL locks and independent connections")
    settings.N8N_WEBSITE_MESSAGE_KEY = "a" * 64
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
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


def test_parallel_status_workers_share_one_window_for_multiple_old_relays(settings):
    if connection.vendor != "postgresql":
        pytest.skip("Requires real PostgreSQL locks and independent connections")
    settings.N8N_WEBSITE_MESSAGE_KEY = "a" * 64
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    rows = [relay(), relay()]
    for row in rows:
        mark_new_relay(row, "payment_request", created=True)
    now = timezone.now()
    WebsiteMessageRelay.objects.filter(pk__in=[row.pk for row in rows]).update(
        state="uncertain", updated_at=now - timedelta(days=2)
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
            return worker.recover_due_status()
        finally:
            connections.close_all()

    with patch.object(worker.carrier, "call", side_effect=carrier), ThreadPoolExecutor(2) as pool:
        first = pool.submit(recover)
        try:
            assert started.wait(10)
            assert pool.submit(recover).result(timeout=10) == 0
        finally:
            release.set()
        assert first.result(timeout=10) == 1
    with patch.object(worker.carrier, "call", side_effect=carrier):
        with patch.object(timezone, "now", return_value=now + timedelta(minutes=1)):
            assert recover() == 0
        with patch.object(timezone, "now", return_value=now + timedelta(minutes=11)):
            assert recover() == 1
    assert set(calls) == {row.pk for row in rows} and len(calls) == 2
