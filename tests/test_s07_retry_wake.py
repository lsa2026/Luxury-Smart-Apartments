"""Durable late-failure wake over the existing worker; no real network."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from apps.reservations import message_source_relay as relay
from apps.reservations import morning07_retry_wake as wake
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_s07_attempt_http as http
from tests import test_s07_resources_v2 as resources_tests

flow, marked, linked, isolated, flags = (
    http.flow,
    http.marked,
    http.linked,
    http.isolated,
    http.flags,
)
pytestmark = pytest.mark.django_db
source = resources_tests.source


def failed(flow, client, *, total=1):
    row, proof, history = flow
    assert http.post(client, proof, first=True).status_code == 200
    pieces = [
        http.physical(proof, n, total, "failed", original=n == 1) for n in range(1, total + 1)
    ]
    proof.update(pieces[-1])
    history.update(total=total, proofs=pieces)
    row.state, row.request_id = "accepted", proof["request_id"]
    row.save(update_fields=["state", "request_id"])
    assert http.post(client, proof).status_code == 200
    return row, proof, history


class Remote:
    def __init__(self, row, rid, *, timeout=False, wrong_rid=False):
        self.row, self.rid = row, rid
        self.calls = []
        self.timeout, self.wrong_rid = timeout, wrong_rid

    def post(self, url, *, json, headers):
        saved = WebsiteMessageExpectation.objects.get()
        ordinal = str(saved.attempts_claimed + 1)
        assert saved.source_binding["s07_retry_wakes"][ordinal]["state"] == "forwarding"
        self.calls.append((url, json, headers))
        if self.timeout:
            raise TimeoutError("synthetic")
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "contract_version": "site01-source-relay-ack-2",
                "relay_ref": str(self.row.pk),
                "job_sha256": self.row.job_sha256,
                "accepted": True,
                "status": "bound",
                "request_id": "wrong-rid" if self.wrong_rid else self.rid,
            },
        )


def later(monkeypatch):
    now = timezone.now() + timedelta(seconds=6)
    monkeypatch.setattr(timezone, "now", lambda: now)


def test_late_callback_wake_keeps_relay_identity_and_fences_before_same_envelope_post(
    flow, client, monkeypatch
):
    row, proof, _ = failed(flow, client)
    remote = Remote(row, proof["request_id"])
    assert wake.forward_due(client=remote) == 0  # At least five seconds.
    later(monkeypatch)
    assert relay.forward_due(client=remote) == {"accepted": 0, "s07_retry_wakes": 1}
    assert wake.forward_due(client=remote) == 0
    row.refresh_from_db()
    assert row.state == "accepted" and row.request_id == proof["request_id"]
    saved = WebsiteMessageExpectation.objects.get()
    assert saved.state == "failed" and saved.attempts_claimed == 1
    assert saved.source_binding["s07_retry_wakes"]["2"]["state"] == "forwarded"
    _, envelope, headers = remote.calls[0]
    assert len(envelope) == 12 and envelope["job_sha256"] == row.job_sha256
    assert envelope["relay_ref"] == str(row.pk)
    scope = http.read(client, {"capability": headers[relay.READ_HEADER]}, row.job_sha256)
    assert scope.status_code == 200
    assert scope.json()["attempt_read_scope"]["next_attempt_ordinal"] == 2
    assert headers[relay.READ_HEADER] not in json.dumps(saved.source_binding)
    http.core_tests.previous.export(
        "late-failure-wake",
        {
            "envelope": envelope,
            "source_response": scope.json(),
            "wake_journal": saved.source_binding["s07_retry_wakes"],
        },
    )


@pytest.mark.parametrize("wrong_rid", [False, True])
def test_ambiguous_or_wrong_ack_never_reopens_wake(flow, client, monkeypatch, wrong_rid):
    row, proof, _ = failed(flow, client)
    remote = Remote(row, proof["request_id"], timeout=not wrong_rid, wrong_rid=wrong_rid)
    later(monkeypatch)
    assert wake.forward_due(client=remote) == 1
    assert http.post(client, proof).status_code == 200  # Duplicate authenticated callback.
    assert wake.forward_due(client=remote) == 0
    assert len(remote.calls) == 1
    saved = WebsiteMessageExpectation.objects.get()
    assert saved.source_binding["s07_retry_wakes"]["2"]["state"] == "unknown"
    assert saved.attempts_claimed == 1


@pytest.mark.parametrize("state", ["accepted", "sent", "delivered", "read"])
def test_nonfailure_callback_never_schedules_automatic_wake(flow, client, state):
    _, proof, history = flow
    http.post(client, proof, first=True)
    one = http.physical(proof, 1, 1, state, original=True)
    proof.update(one)
    history.update(total=1, proofs=[one])
    assert http.post(client, proof).status_code == 200
    assert not WebsiteMessageExpectation.objects.get().source_binding["s07_wake_pending"]


def test_late_sent_then_failed_cancels_pending_auto_wake(flow, client, monkeypatch):
    row, proof, history = failed(flow, client)
    sent = http.physical(proof, 1, 1, "sent", original=True)
    history["proofs"][0]["observed_at_epoch"] += 1
    proof.update(history["proofs"][0])
    history["proofs"].insert(0, sent)
    assert http.post(client, proof).status_code == 200
    saved = WebsiteMessageExpectation.objects.get()
    assert saved.state == "failed"  # Preserve both historical observations.
    assert saved.source_binding["s07_retry_wakes"]["2"]["state"] == "cancelled"
    later(monkeypatch)
    assert wake.forward_due(client=Remote(row, proof["request_id"])) == 0


def test_third_total_attempt_never_schedules_fourth_auto_wake(flow, client):
    failed(flow, client, total=3)
    assert not WebsiteMessageExpectation.objects.get().source_binding["s07_wake_pending"]


@pytest.mark.parametrize("kind", ["payment_link", "payment_success", "loyalty_invitation"])
def test_same_wake_worker_uses_actual_financial_or_registry_domain(
    source, monkeypatch, client, kind
):
    if kind == "payment_success":
        resources_tests.pay(source)
    row = relay.WebsiteMessageRelay.objects.get(message_type=kind)
    with transaction.atomic():
        event, _ = relay.current_event(row)
    prepared = http.core_tests.prepare((source, event, {kind: row}), kind, monkeypatch)
    own_flow = http.flow_for(prepared, monkeypatch)
    row, proof, _ = failed(own_flow, client)
    later(monkeypatch)
    remote = Remote(row, proof["request_id"])
    assert wake.forward_due(client=remote) == 1
    assert len(remote.calls) == 1
    assert remote.calls[0][1]["source_kind"] == (
        "core"
        if kind == "loyalty_invitation"
        else "payment"
        if kind == "payment_success"
        else "payment_link"
    )


@pytest.mark.parametrize("change", ["phone", "pause"])
def test_current_recipient_change_or_pause_blocks_pending_wake(
    flow, client, monkeypatch, settings, change
):
    row, proof, _ = failed(flow, client)
    if change == "phone":
        http.core_tests.update(
            http.core_tests.comms.MorningStay.objects.get(pk=row.stay_id),
            guest_phone="+16502530001",
        )
    else:
        settings.MESSAGE_SOURCE_RELAY_ENABLED = False
    later(monkeypatch)
    remote = Remote(row, proof["request_id"])
    assert wake.forward_due(client=remote) == 0
    assert not remote.calls


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_workers_fence_one_wake_post(flow, client, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("Requires actual isolated PostgreSQL row locks")
    row, proof, _ = failed(flow, client)
    later(monkeypatch)
    remote = Remote(row, proof["request_id"])
    barrier = Barrier(2)

    def run():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return wake.forward_due(client=remote)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert sum(results) == 1 and len(remote.calls) == 1
    assert WebsiteMessageExpectation.objects.get().attempts_claimed == 1
