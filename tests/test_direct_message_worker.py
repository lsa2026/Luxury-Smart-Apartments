import json
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.test import Client
from django.utils import timezone

from apps.notifications import direct_message_worker as worker
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests import test_payment_request_source as source_tests
from tests.test_direct_message_current import direct_enabled  # noqa: F401
from tests.test_direct_message_result import observed, snapshot
from tests.test_payment_request_source import journal
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401

pytestmark = pytest.mark.django_db
KEY = "a" * 64
fresh = source_tests.fresh


def test_n8n_commit_callback_before_response_and_duplicate_worker(fresh, direct_enabled):  # noqa: F811
    _, request = fresh
    row = journal(request)
    value = observed(snapshot(business_id=str(row.pk)), "sent", 1796342400)
    calls = []

    def n8n(remote):
        body = json.loads(remote.content)
        calls.append(body)
        assert set(body) == {"contract_version", "operation", "source", "business_id"}
        assert remote.headers["Authorization"] == "Bearer " + KEY
        response = Client().post(
            "/integrations/website-messages/receipt/",
            data=json.dumps(value),
            content_type="application/json",
            secure=True,
            HTTP_AUTHORIZATION="Bearer " + KEY,
        )
        assert response.status_code == 200, response.content
        return httpx.Response(202, json=value)

    with httpx.Client(transport=httpx.MockTransport(n8n)) as remote:
        assert worker.forward_due(client=remote) == 1
        assert worker.forward_due(client=remote) == 0
    row.refresh_from_db()
    assert len(calls) == 1 and row.direct_transport["result"]["state"] == "sent"
    request.refresh_from_db()
    assert request.status == "open"  # Sending a link never establishes payment.
    delivery = row.payment_request_delivery
    delivery.refresh_from_db()
    assert delivery.status == "sent" and delivery.sent_at is not None


def test_timeout_reconciles_status_only_same_business(fresh, direct_enabled):  # noqa: F811
    _, request = fresh
    row = journal(request)
    calls = []

    def n8n(remote):
        body = json.loads(remote.content)
        calls.append(body["operation"])
        if body["operation"] == "submit":
            raise httpx.ReadTimeout("synthetic lost response")
        return httpx.Response(200, json=snapshot(business_id=str(row.pk)))

    with (
        httpx.Client(transport=httpx.MockTransport(n8n)) as remote,
        patch("apps.payments.payment_request_source.alert") as alert,
    ):
        worker.forward_due(client=remote)
        row.refresh_from_db()
        assert row.state == "uncertain"
        assert worker.forward_due(client=remote) == 0
        assert worker.recover_due_status(client=remote) == 0
        with patch.object(timezone, "now", return_value=row.next_status_check_at):
            assert worker.recover_due_status(client=remote) == 1
    alert.assert_called_once_with(row.payment_request_delivery_id, "uncertain")
    assert calls == ["submit", "status"]
    row.refresh_from_db()
    assert row.state == "accepted" and row.direct_transport["result"]["send_success"] is False


def test_old_uncertain_check_budget_and_late_receipt(fresh, direct_enabled):  # noqa: F811
    row = journal(fresh[1])
    now = timezone.now()
    WebsiteMessageRelay.objects.filter(pk=row.pk).update(
        state="uncertain", updated_at=now - timedelta(days=5)
    )
    with patch.object(worker.carrier, "call", side_effect=TimeoutError) as outbound:
        for elapsed, expected in [(0, 1), (1, 0), (29, 0), (30, 1), (149, 0), (150, 1), (600, 0)]:
            with patch.object(timezone, "now", return_value=now + timedelta(minutes=elapsed)):
                assert worker.forward_due() == 0
                assert worker.recover_due_status() == expected
    assert [call.args for call in outbound.call_args_list] == [
        ("payment_request", row.pk, "status")
    ] * 3
    row.refresh_from_db()
    assert row.state == "uncertain" and row.status_check_count == 3
    value = observed(snapshot(business_id=str(row.pk)), "delivered", 1796342400)
    response = Client().post(
        "/integrations/website-messages/receipt/",
        data=json.dumps(value),
        content_type="application/json",
        secure=True,
        HTTP_AUTHORIZATION="Bearer " + KEY,
    )
    assert response.status_code == 200, response.content
    row.refresh_from_db()
    assert row.state == "accepted" and row.reason == "direct_delivered"


def test_old_uncertain_and_manual_sent_payment_are_never_claimed(fresh, direct_enabled, settings):  # noqa: F811
    _, request = fresh
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    row = journal(request)
    WebsiteMessageRelay.objects.filter(pk=row.pk).update(state="uncertain")
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    with patch("apps.notifications.direct_message_client.call") as outbound:
        assert worker.forward_due() == 0
        outbound.assert_not_called()
    row.refresh_from_db()
    assert row.state == "uncertain" and row.direct_transport == {}


def test_cutover_does_not_forward_old_pending_or_retry_wakes(fresh, settings):
    from apps.reservations import message_source_relay

    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    row = journal(fresh[1])
    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = "2020-01-01T00:00:00Z"
    with (
        patch("apps.reservations.morning07_source_update.forward_direct_due", return_value=0),
        patch("apps.reservations.morning07_retry_wake.forward_due") as morning_wake,
        patch("apps.reservations.website_retry_wake.forward_due") as website_wake,
        patch.object(message_source_relay, "post_source") as legacy_send,
    ):
        assert message_source_relay.forward_due() == {"accepted": 0}
    morning_wake.assert_not_called()
    website_wake.assert_not_called()
    legacy_send.assert_not_called()
    row.refresh_from_db()
    assert row.state == "pending" and row.direct_transport == {} and row.request_id == ""


def test_root_receipt_path_rejects_direct_owner_before_any_root_get(fresh, direct_enabled):  # noqa: F811
    from apps.reservations import message_receipts

    row = journal(fresh[1])
    with patch.object(message_receipts, "fetch", side_effect=AssertionError("Root called")):
        with pytest.raises(ValueError, match="owner_mismatch"):
            message_receipts.reconcile(row.pk, "synthetic", "synthetic")


def test_receipt_remains_importable_while_producer_paused(fresh, direct_enabled, settings):  # noqa: F811
    _, request = fresh
    row = journal(request)
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    value = observed(snapshot(business_id=str(row.pk)), "read", 1796342400)
    response = Client().post(
        "/integrations/website-messages/receipt/",
        data=json.dumps(value),
        content_type="application/json",
        secure=True,
        HTTP_AUTHORIZATION="Bearer " + KEY,
    )
    assert response.status_code == 200, response.content
    row.refresh_from_db()
    assert row.direct_transport["result"]["state"] == "read"
    assert worker.forward_due() == 0


def test_direct_status_round_does_not_starve_existing_legacy_work():
    from apps.reservations import message_source_relay

    with (
        patch.object(worker, "forward_due", return_value=1),
        patch("apps.reservations.morning07_retry_wake.forward_due", return_value=1) as legacy,
    ):
        value = message_source_relay.forward_due()
    legacy.assert_called_once()
    assert value == {"accepted": 0, "s07_retry_wakes": 1, "direct_processed": 1}


def test_blocked_message_does_not_starve_another_direct_message(direct_enabled):  # noqa: F811
    from apps.notifications.direct_message_ownership import mark_new_relay
    from tests.test_direct_message_ownership import relay

    first, second = relay(), relay()
    for row in (first, second):
        mark_new_relay(row, "payment_request", created=True)

    def current(source, business_id):
        return {"state": "blocked" if business_id == str(first.pk) else "ready"}

    with (
        patch.object(worker, "current", side_effect=current),
        patch.object(
            worker.carrier, "call", return_value=snapshot(business_id=str(second.pk))
        ) as outgoing,
    ):
        assert worker.forward_due() == 0
        outgoing.assert_not_called()
        assert worker.forward_due() == 1
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.state == "pending" and "result" not in first.direct_transport
    assert second.state == "accepted" and second.direct_transport["result"]["total_attempts"] == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"claim_attempted": 0},
        {"provider_post_attempted": True},
        {"business_id": "different-business"},
        {"reason": "other"},
        {"extra": "field"},
    ],
)
def test_arbitrary_conflict_is_never_wait_permission(direct_enabled, changes):  # noqa: F811
    value = {
        "contract_version": "yc20-direct-source-wait-1",
        "source": "morning07",
        "business_id": "synthetic-business",
        "reason": "source_projection_pending",
        "claim_attempted": False,
        "provider_post_attempted": False,
    } | changes
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(409, json=value))
    ) as remote:
        with pytest.raises(ValueError) as error:
            worker.carrier.call("morning07", "synthetic-business", "submit", client=remote)
    assert not isinstance(error.value, worker.carrier.SourceProjectionPending)
