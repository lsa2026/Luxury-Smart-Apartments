from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from apps.notifications import direct_message_worker as worker
from apps.notifications.direct_message_ownership import mark_new_relay
from apps.reservations import morning_immediate_payment as immediate
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests import test_s07_core_v2 as core_tests
from tests.test_direct_message_current import direct_enabled  # noqa: F401
from tests.test_direct_message_ownership import relay
from tests.test_direct_message_result import snapshot

pytestmark = pytest.mark.django_db
marked, linked, flags, isolated = (
    core_tests.marked,
    core_tests.linked,
    core_tests.flags,
    core_tests.isolated,
)


def payment_row():
    row = relay()
    row.scenario, row.financial = "07", False
    row.save(update_fields=["scenario", "financial"])
    mark_new_relay(row, "morning07", created=True)
    return row


def test_wake_occurs_only_after_commit_and_rollback_discards_it(direct_enabled):  # noqa: F811
    row = payment_row()
    with patch("apps.reservations.tasks.send_morning_payment_link_now.delay") as send:
        with TestCase.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                immediate.wake_after_commit(row)
                send.assert_not_called()
        send.assert_called_once_with(str(row.pk))
        send.reset_mock()
        with TestCase.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                immediate.wake_after_commit(row)
                transaction.set_rollback(True)
        send.assert_not_called()


def test_broker_failure_keeps_same_durable_pending_resource(direct_enabled):  # noqa: F811
    row = payment_row()
    with (
        patch(
            "apps.reservations.tasks.send_morning_payment_link_now.delay",
            side_effect=ConnectionError,
        ),
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        immediate.wake_after_commit(row)
    row.refresh_from_db()
    assert row.state == "pending" and row.request_id == ""


def test_site_trigger_sends_only_exact_payment(direct_enabled):  # noqa: F811
    row = payment_row()
    other = payment_row()
    calls = []
    with (
        patch(
            "apps.reservations.morning07_source_update.forward_direct_due",
            side_effect=lambda **kw: calls.append(("data", kw)),
        ),
        patch.object(worker, "current", return_value={"state": "ready"}),
        patch.object(
            worker.carrier,
            "call",
            side_effect=lambda source, business, operation, **kw: calls.append(
                (operation, str(business))
            )
            or snapshot(business_id=str(business)),
        ),
    ):
        assert immediate.deliver(row.pk) == 1
        assert immediate.deliver(row.pk) == 0
    assert calls == [("data", {"client": None, "stay_id": row.stay_id}), ("submit", str(row.pk))]
    other.refresh_from_db()
    assert other.state == "pending" and other.direct_transport.get("result") is None


def test_new_resource_schedules_once_before_core_delivery(marked, direct_enabled):  # noqa: F811
    from apps.reservations import morning07_resources_v2 as resources

    stay, _, _ = marked
    with (
        patch("apps.reservations.tasks.send_morning_payment_link_now.delay") as send,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        with transaction.atomic():
            resources.register_financial(stay)
            resources.register_financial(stay)
            send.assert_not_called()
    link = WebsiteMessageRelay.objects.get(stay_id=stay.pk, message_type="payment_link")
    send.assert_called_once_with(str(link.pk))
    assert WebsiteMessageRelay.objects.filter(
        stay_id=stay.pk, message_type="house_rules", state="pending"
    ).exists()


def test_ambiguous_submit_leaves_status_to_recovery_when_task_is_delivered_again(direct_enabled):  # noqa: F811
    row = payment_row()
    operations = []

    def carrier(source, business, operation, **kw):
        operations.append(operation)
        if operation == "submit":
            raise TimeoutError
        return snapshot(business_id=str(business))

    with (
        patch("apps.reservations.morning07_source_update.forward_direct_due"),
        patch.object(worker, "current", return_value={"state": "ready"}),
        patch.object(worker.carrier, "call", side_effect=carrier),
    ):
        immediate.deliver(row.pk)
        immediate.deliver(row.pk)
    assert operations == ["submit"]


@pytest.mark.parametrize(
    "change", [{"scenario": "08"}, {"message_type": "house_rules"}, {"direct_transport": {}}]
)
def test_targeted_task_cannot_send_another_kind_or_owner(direct_enabled, change):  # noqa: F811
    row = payment_row()
    WebsiteMessageRelay.objects.filter(pk=row.pk).update(**change)
    with patch.object(worker.carrier, "call") as send:
        assert immediate.deliver(row.pk) == 0
        send.assert_not_called()


def test_existing_tick_prioritizes_payment_without_waiting_for_unrelated_core(direct_enabled):  # noqa: F811
    other = relay()
    mark_new_relay(other, "payment_request", created=True)
    WebsiteMessageRelay.objects.filter(pk=other.pk).update(
        updated_at=timezone.now() - timedelta(days=1)
    )
    row = payment_row()
    with (
        patch.object(worker, "current", return_value={"state": "ready"}),
        patch.object(
            worker.carrier, "call", return_value=snapshot(business_id=str(row.pk))
        ) as send,
    ):
        assert worker.forward_due() == 1
    assert str(send.call_args.args[1]) == str(row.pk)
    other.refresh_from_db()
    assert other.state == "pending"


def test_unavailable_payment_does_not_starve_another_message(direct_enabled):  # noqa: F811
    other = relay()
    mark_new_relay(other, "payment_request", created=True)
    row = payment_row()

    def current(source, business):
        if business == str(row.pk):
            raise ValueError("synthetic_source_unavailable")
        return {"state": "ready"}

    with (
        patch.object(worker, "current", side_effect=current),
        patch.object(
            worker.carrier, "call", return_value=snapshot(business_id=str(other.pk))
        ) as send,
    ):
        assert worker.forward_due() == 0
        assert worker.forward_due() == 1
    assert str(send.call_args.args[1]) == str(other.pk)
