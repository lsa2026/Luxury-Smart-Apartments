"""Actual PG shared fence and immutable identity, isolated synthetic rows."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from unittest.mock import patch

import pytest
from django.db import DatabaseError, connection, connections, transaction

from apps.core.hostaway_paid_purchase import (
    apply_release_policy,
    evaluate_paid_booking,
    evaluate_source_record,
)
from apps.core.models import MarketingEventReceipt
from apps.core.paid_feed_models import PaidPurchaseIdentity
from apps.core.paid_feed_sync import sync_site_paid_source
from apps.core.paid_source_identity import canonical_purchase_fence, freeze_source_identity
from apps.payments.purchase_receipts import receipt_for
from apps.reservations.models import Reservation
from tests.test_hostaway_paid_source import charge, raw, release_control
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import client_for, document, source_settings, stay  # noqa: F401

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Native PG fence/trigger"),
]


def test_feed_claim_then_future_browser_cannot_mint_second_transaction():
    # Source observation before the later Site correlation exists.
    row = evaluate_paid_booking(raw(), [charge()])
    control = release_control()
    apply_release_policy(row, control)
    reservation, _, attempt = stay()
    reservation.hostaway_reservation_id = 99980001
    reservation.save()
    entered, release = Event(), Event()

    def source():
        try:
            with transaction.atomic():
                freeze_source_identity(row, control)
                entered.set()
                assert release.wait(10)
        finally:
            connections.close_all()

    def browser():
        try:
            return receipt_for(attempt)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        source_result = pool.submit(source)
        assert entered.wait(10)
        browser_result = pool.submit(browser)
        try:
            with pytest.raises(TimeoutError):
                browser_result.result(timeout=0.2)
        finally:
            release.set()
        source_result.result(timeout=10)
        assert browser_result.result(timeout=10) is None
    assert PaidPurchaseIdentity.objects.get().owner == "feed"
    assert MarketingEventReceipt.objects.count() == 0


def test_browser_first_source_rechecks_canonical_receipt_under_same_fence():
    reservation, _, attempt = stay()
    control = release_control()
    entered, release = Event(), Event()

    def browser():
        try:
            with canonical_purchase_fence(reservation.hostaway_reservation_id):
                receipt = receipt_for(attempt)
                entered.set()
                assert release.wait(10)
                return receipt.object_reference_hash
        finally:
            connections.close_all()

    def source():
        try:
            with canonical_purchase_fence(reservation.hostaway_reservation_id):
                row = evaluate_paid_booking(document(reservation), [], reservation=reservation)
                apply_release_policy(row, control)
                freeze_source_identity(row, control)
                return row["order_id"]
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        browser_result = pool.submit(browser)
        assert entered.wait(10)
        source_result = pool.submit(source)
        try:
            with pytest.raises(TimeoutError):
                source_result.result(timeout=0.2)
        finally:
            release.set()
        assert browser_result.result(timeout=10) == source_result.result(timeout=10)
    assert PaidPurchaseIdentity.objects.get().owner == "website"
    assert MarketingEventReceipt.objects.count() == 1


def test_canonical_identity_cannot_be_updated_or_deleted():
    control = release_control()
    row = evaluate_paid_booking(raw(), [charge()])
    apply_release_policy(row, control)
    freeze_source_identity(row, control)
    identity = PaidPurchaseIdentity.objects.get()
    for change in (
        lambda: PaidPurchaseIdentity.objects.filter(pk=identity.pk).update(order_id="replacement"),
        lambda: PaidPurchaseIdentity.objects.filter(pk=identity.pk).delete(),
    ):
        with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
            change()
    identity.refresh_from_db()
    assert identity.order_id == row["order_id"] and identity.owner == "feed"


def test_source_commit_does_not_wait_on_financial_fk_while_payment_waits_on_identity():
    reservation, _, attempt = stay()
    release_control()
    financial_locked, source_fenced = Event(), Event()
    evaluate = evaluate_source_record

    def observe(*args, **kwargs):
        source_fenced.set()
        return evaluate(*args, **kwargs)

    def payment():
        try:
            with transaction.atomic():
                Reservation.objects.select_for_update().get(pk=reservation.pk)
                financial_locked.set()
                assert source_fenced.wait(10)
                return receipt_for(attempt).object_reference_hash
        finally:
            connections.close_all()

    def source():
        try:
            return sync_site_paid_source(client=client_for(reservation), source_revision="b" * 40)
        finally:
            connections.close_all()

    with (
        patch("apps.core.paid_feed_sync.evaluate_source_record", side_effect=observe),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        payment_result = pool.submit(payment)
        assert financial_locked.wait(10)
        source_result = pool.submit(source)
        assert source_result.result(timeout=15)["status"] == "complete"
        assert payment_result.result(timeout=15) == PaidPurchaseIdentity.objects.get().order_id
