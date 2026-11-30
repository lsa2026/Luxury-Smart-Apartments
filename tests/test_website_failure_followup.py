"""Source notice courier only: no carrier/provider/SMTP/Telegram network calls."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import Mock, patch

import pytest
from django.db import close_old_connections, connection
from django.utils import timezone

from apps.reservations import website_retry_wake as wakes
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_website_physical_attempts as base

enabled = base.enabled
setup_extension = base.setup_extension
active = base.active
due = base.due
planned = base.planned
fresh = base.fresh
isolated_settings = base.isolated_settings
flow = base.flow
pytestmark = pytest.mark.django_db


def terminal(flow, client, monkeypatch):
    row, proof, history = base.fail_first(flow, client, monkeypatch)
    prior = WebsiteMessageExpectation.objects.get()
    epoch = prior.prepared_at_epoch
    current = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: current + timedelta(seconds=10))
    observations = [base.physical(prior, n, total=3, epoch=epoch + n * 5) for n in (1, 2, 3)]
    history.update(
        total=3, proofs=observations, fence=datetime.fromtimestamp(epoch + 20, UTC).isoformat()
    )
    proof.update(observations[-1])
    with patch.object(base.payment_tests.source, "alert") as alert:
        result = base.post(client, proof)
        assert result.status_code == 200, result.content
        # Source20 owns the full notice; no duplicate generic mail.
        alert.assert_not_called()
    prior.refresh_from_db()
    assert prior.state == "failed" and prior.attempts_claimed == 3
    assert prior.source_binding["website_notice_pending"] is True
    assert prior.source_binding["website_wake_pending"] is False
    return row, proof, history


def acknowledge(remote, request_id):
    remote.post.return_value.status_code = 202
    remote.post.return_value.json.return_value = {
        "contract_version": "yc20-website-failure-followup-ack-1",
        "request_id": request_id,
        "accepted": True,
        "dispatch_allowed": False,
    }


@pytest.mark.parametrize("outcome", [202, 200, 404, 503, "timeout", "bad_ack"])
def test_terminal_notice_is_exact_two_fields_once_with_no_cap_or_sender(
    flow, client, monkeypatch, outcome
):
    row, proof, history = terminal(flow, client, monkeypatch)
    remote = Mock()
    if outcome == "timeout":
        remote.post.side_effect = TimeoutError("synthetic")
    elif outcome in {202, "bad_ack"}:
        acknowledge(remote, proof["request_id"])
        if outcome == "bad_ack":
            remote.post.return_value.json.return_value["request_id"] = "mismatched"
    else:
        remote.post.return_value.status_code = outcome
    assert wakes.forward_due(client=remote) == 1
    assert remote.post.call_count == 1
    args = remote.post.call_args.kwargs
    assert args == {
        "json": {
            "contract_version": "yc20-website-failure-followup-1",
            "request_id": proof["request_id"],
        }
    }
    prior = WebsiteMessageExpectation.objects.get()
    expected = (
        "wake_accepted" if outcome == 202 else "wake_rejected" if outcome == 404 else "wake_unknown"
    )
    assert prior.source_binding["website_failure_followup"]["state"] == expected
    assert wakes.forward_due(client=remote) == 0
    assert base.post(client, proof).status_code == 200
    assert wakes.forward_due(client=remote) == 0
    assert remote.post.call_count == 1
    row.refresh_from_db()
    assert row.request_id == proof["request_id"] and row.state == "accepted"


def test_signed_late_failure_advisory_preserves_sent_and_never_grants_another_attempt(
    flow, client, monkeypatch
):
    row, proof, history = flow
    assert base.post(client, proof).status_code == 200
    prior = WebsiteMessageExpectation.objects.get()
    epoch = int(timezone.now().timestamp())
    sent = base.physical(prior, 1, total=1, state="sent", epoch=epoch)
    history.update(total=1, proofs=[sent])
    proof.update(sent)
    assert base.post(client, proof).status_code == 200
    prior.refresh_from_db()
    assert not prior.source_binding.get("website_notice_pending")
    failed = base.physical(prior, 1, total=1, state="failed", epoch=epoch + 1)
    history["proofs"].append(failed)
    proof.update(failed)
    result = base.post(client, proof)
    assert result.status_code == 200 and "read_authorization" not in result.json()
    prior.refresh_from_db()
    assert prior.source_binding["website_notice_pending"] is True
    assert prior.source_binding["website_wake_pending"] is False
    if row.scenario == "01":
        row.payment_request_delivery.refresh_from_db()
        assert row.payment_request_delivery.status == "sent"
    remote = Mock()
    acknowledge(remote, proof["request_id"])
    assert wakes.forward_due(client=remote) == 1
    assert len(remote.post.call_args.kwargs["json"]) == 2
    assert wakes.forward_due(client=remote) == 0


def test_unknown_or_ordinary_sent_is_not_a_failure_notice(flow, client):
    row, proof, history = flow
    assert base.post(client, proof).status_code == 200
    prior = WebsiteMessageExpectation.objects.get()
    p = base.physical(prior, 1, total=1, state="accepted", epoch=int(timezone.now().timestamp()))
    history.update(total=1, proofs=[p])
    proof.update(p)
    assert base.post(client, proof).status_code == 200
    prior.refresh_from_db()
    assert prior.state == "uncertain" and not prior.source_binding.get("website_notice_pending")
    remote = Mock()
    assert wakes.forward_due(client=remote) == 0
    remote.post.assert_not_called()


def test_notice_pause_and_terminal_proof_change_cannot_rearm_claimed_wake(
    flow, client, monkeypatch, settings
):
    row, proof, history = terminal(flow, client, monkeypatch)
    remote = Mock()
    acknowledge(remote, proof["request_id"])
    settings.MESSAGE_SHARED_WEBSITE_ATTEMPTS_ENABLED = False
    assert wakes.forward_due(client=remote) == 0
    remote.post.assert_not_called()
    settings.MESSAGE_SHARED_WEBSITE_ATTEMPTS_ENABLED = True
    assert wakes.forward_due(client=remote) == 1
    prior = WebsiteMessageExpectation.objects.get()
    count = prior.attempts_claimed
    assert base.post(client, proof).status_code == 200
    prior.refresh_from_db()
    assert prior.attempts_claimed == count
    assert wakes.forward_due(client=remote) == 0


@pytest.mark.django_db(transaction=True)
def test_two_couriers_commit_one_notice_fence_before_the_network(flow, client, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("Real PostgreSQL row locks")
    _, proof, _ = terminal(flow, client, monkeypatch)
    remote = Mock()
    acknowledge(remote, proof["request_id"])
    gate = Barrier(2)

    def run(_):
        close_old_connections()
        try:
            gate.wait(timeout=10)
            return wakes.forward_failure_notices(client=remote)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, range(2))) == [0, 1]
    assert remote.post.call_count == 1
    prior = WebsiteMessageExpectation.objects.get()
    assert prior.source_binding["website_failure_followup"]["state"] == "wake_accepted"
    assert prior.attempts_claimed == 3
