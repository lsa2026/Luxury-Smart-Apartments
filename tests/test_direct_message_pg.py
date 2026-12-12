from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection, connections

from apps.notifications import direct_message_worker as worker
from apps.notifications.direct_message_ownership import mark_new_relay
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests.test_direct_message_ownership import relay
from tests.test_direct_message_result import snapshot

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("targeted", [False, True])
def test_parallel_worker_recovers_status_without_second_submission(settings, targeted):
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
            assert second.result(timeout=10) == 1
        finally:
            release.set()
        assert first.result(timeout=10) == 1
    assert operations.count("submit") == 1 and operations.count("status") == 1
    saved = WebsiteMessageRelay.objects.get(pk=row.pk)
    assert saved.state == "accepted"
    assert saved.direct_transport["result"]["total_attempts"] == 1
