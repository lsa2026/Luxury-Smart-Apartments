"""Committed payment links use the existing exact-row carrier immediately."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection, transaction
from django.test import TestCase

from apps.notifications import direct_message_worker as worker
from apps.notifications.direct_message_ownership import mark_new_relay
from apps.payments import payment_link_tasks as tasks
from apps.payments import payment_request_source as source
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests import test_direct_message_current as current_tests
from tests import test_payment_request_source as source_tests
from tests.test_direct_message_ownership import relay
from tests.test_direct_message_result import snapshot
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401

fresh = source_tests.fresh
direct_enabled = current_tests.direct_enabled
pytestmark = pytest.mark.django_db


def test_registration_wakes_after_commit_once_and_rollback_discards(fresh, direct_enabled):  # noqa: F811
    _, request = fresh
    with (
        patch.object(tasks.forward_payment_link_now, "delay") as send,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        delivery = source_tests.delivery(request)
        first = source.register(delivery.pk)
        assert source.register(delivery.pk) == first
        send.assert_not_called()
    send.assert_called_once_with(first["relay_ref"])
    with (
        patch.object(tasks.forward_payment_link_now, "delay") as send,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        with transaction.atomic():
            another = source_tests.delivery(request, sequence=2)
            source.register(another.pk)
            transaction.set_rollback(True)
    send.assert_not_called()


def test_actual_delivery_task_chain_reaches_authenticated_source_without_a_tick(
    fresh, direct_enabled
):  # noqa: F811
    _, request = fresh
    unrelated = relay()
    mark_new_relay(unrelated, "payment_request", created=True)
    calls = []

    def carrier(source_name, business_id, operation, **kwargs):
        row = WebsiteMessageRelay.objects.get(pk=business_id)
        response = current_tests.read(row)
        assert response.status_code == 200 and response.json()["state"] == "ready"
        calls.append((source_name, str(business_id), operation))
        return snapshot(business_id=str(business_id))

    with (
        patch.object(
            tasks.deliver_payment_request_task,
            "delay",
            side_effect=tasks.deliver_payment_request_task.run,
        ),
        patch.object(
            tasks.forward_payment_link_now, "delay", side_effect=tasks.forward_payment_link_now.run
        ),
        patch.object(worker.carrier, "call", side_effect=carrier),
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        delivery = tasks.queue_delivery(request.pk)
    row = WebsiteMessageRelay.objects.get(payment_request_delivery=delivery)
    assert calls == [("payment_request", str(row.pk), "submit")]
    assert tasks.forward_payment_link_now.run(row.pk) == 0
    unrelated.refresh_from_db()
    assert unrelated.state == "pending" and unrelated.request_id == ""
    request.refresh_from_db()
    assert request.status == "open"


def test_broker_failure_retains_same_pending_link_for_existing_tick(fresh, direct_enabled):  # noqa: F811
    with (
        patch.object(tasks.forward_payment_link_now, "delay", side_effect=ConnectionError),
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        row = source_tests.journal(fresh[1])
    row.refresh_from_db()
    assert row.state == "pending" and row.request_id == ""
    other = relay()
    mark_new_relay(other, "payment_request", created=True)
    with patch.object(
        worker.carrier, "call", return_value=snapshot(business_id=str(row.pk))
    ) as send:
        assert worker.forward_due() == 1
    assert str(send.call_args.args[1]) == str(row.pk)
    other.refresh_from_db()
    assert other.state == "pending"


def test_timeout_task_redelivery_leaves_status_to_recovery(fresh, direct_enabled):  # noqa: F811
    row = source_tests.journal(fresh[1])
    operations = []

    def carrier(source_name, business_id, operation, **kwargs):
        operations.append(operation)
        if operation == "submit":
            raise TimeoutError
        return snapshot(business_id=str(business_id))

    with patch.object(worker.carrier, "call", side_effect=carrier), patch.object(source, "alert"):
        tasks.forward_payment_link_now.run(row.pk)
        tasks.forward_payment_link_now.run(row.pk)
    assert operations == ["submit"]


@pytest.mark.parametrize(
    "change",
    [
        {"message_type": "payment_success"},
        {"scenario": "02"},
        {"direct_transport": {}},
        {"financial": False},
    ],
)
def test_exact_task_rejects_other_kinds_and_owners(fresh, direct_enabled, change):  # noqa: F811
    row = source_tests.journal(fresh[1])
    WebsiteMessageRelay.objects.filter(pk=row.pk).update(**change)
    with patch.object(worker.carrier, "call") as send:
        assert tasks.forward_payment_link_now.run(row.pk) == 0
    send.assert_not_called()


def test_pause_keeps_owned_link_without_sending(fresh, direct_enabled, settings):  # noqa: F811
    row = source_tests.journal(fresh[1])
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    with patch.object(worker.carrier, "call") as send:
        assert tasks.forward_payment_link_now.run(row.pk) == 0
    send.assert_not_called()
    row.refresh_from_db()
    assert row.state == "pending" and row.direct_transport["owner"] == "n8n_ycloud"


@pytest.mark.django_db(transaction=True)
def test_duplicate_exact_workers_commit_one_submission(fresh, direct_enabled):  # noqa: F811
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")
    with patch.object(tasks, "dispatch_direct_link"):
        row = source_tests.journal(fresh[1])
    submitted, release = Event(), Event()
    operations = []

    def carrier(source_name, business_id, operation, **kwargs):
        operations.append(operation)
        if operation == "submit":
            submitted.set()
            assert release.wait(15)
        return snapshot(business_id=str(business_id))

    def run():
        close_old_connections()
        try:
            return tasks.forward_payment_link_now.run(row.pk)
        finally:
            close_old_connections()

    with (
        patch.object(worker.carrier, "call", side_effect=carrier),
        patch("apps.notifications.direct_message_status._publish"),
        ThreadPoolExecutor(2) as pool,
    ):
        first = pool.submit(run)
        try:
            assert submitted.wait(15)
            assert pool.submit(run).result(timeout=15) == 0
        finally:
            release.set()
        assert first.result(timeout=15) == 1
    assert operations == ["submit"]
