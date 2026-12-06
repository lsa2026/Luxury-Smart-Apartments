"""Real PostgreSQL locks/transactions, fake read-only Hostaway, no export/send."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import Mock, patch

import pytest
from django.db import connection, connections

from apps.core.paid_feed_models import PaidPurchaseBatch, PaidPurchaseCandidate, PaidPurchaseControl
from apps.core.paid_feed_sync import sync_site_paid_source
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import client_for, document, source_settings, stay  # noqa: F401

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL row locks"),
]


def test_concurrent_worker_does_not_repeat_provider_read():
    reservation, _, _ = stay()
    first = client_for(reservation)
    entered, release = Event(), Event()

    def read(identity):
        entered.set()
        assert release.wait(timeout=10)
        return document(reservation)

    first.get_reservation_invoice_data.side_effect = read

    def worker():
        try:
            return sync_site_paid_source(client=first, source_revision="c" * 40)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        try:
            assert entered.wait(timeout=10)
            duplicate = Mock()
            assert sync_site_paid_source(client=duplicate, source_revision="c" * 40) == {
                "status": "busy"
            }
            duplicate.get_reservation_invoice_data.assert_not_called()
        finally:
            release.set()
        assert future.result(timeout=15)["status"] == "complete"
    assert PaidPurchaseBatch.objects.count() == 1 and PaidPurchaseCandidate.objects.count() == 1


def test_fault_after_inserts_rolls_back_batch_and_checkpoint():
    reservation, _, _ = stay()
    real_bulk = PaidPurchaseCandidate.objects.bulk_create

    def insert_then_fail(rows):
        real_bulk(rows)
        raise RuntimeError("synthetic database fault after inserts")

    with patch.object(PaidPurchaseCandidate.objects, "bulk_create", side_effect=insert_then_fail):
        result = sync_site_paid_source(client=client_for(reservation), source_revision="c" * 40)
    assert result["status"] == "failed"
    assert PaidPurchaseBatch.objects.count() == PaidPurchaseCandidate.objects.count() == 0
    control = PaidPurchaseControl.objects.get()
    assert control.current_batch_id is None and control.lease is None


def test_cancelled_refresh_keeps_same_order_pending_and_never_reopens():
    reservation, _, _ = stay()
    client = client_for(reservation)
    assert sync_site_paid_source(client=client, source_revision="c" * 40)["status"] == "complete"
    original = PaidPurchaseCandidate.objects.get()
    batch = PaidPurchaseBatch.objects.get()
    batch.observed_at -= timedelta(days=1)
    batch.save()
    client.get_reservation_invoice_data.return_value = document(reservation, status="cancelled")
    assert sync_site_paid_source(client=client, source_revision="c" * 40)["status"] == "complete"
    current = PaidPurchaseControl.objects.get().current_batch
    candidate = current.candidates.get()
    assert (
        candidate.record_state == "retraction_pending" and candidate.order_id == original.order_id
    )
    current.observed_at -= timedelta(days=1)
    current.save()
    client.get_reservation_invoice_data.return_value = document(reservation)
    assert sync_site_paid_source(client=client, source_revision="c" * 40)["status"] == "complete"
    candidate = PaidPurchaseControl.objects.get().current_batch.candidates.get()
    assert (
        candidate.record_state == "retraction_pending"
        and "adjustment_review_pending" in candidate.withheld_reasons
    )
