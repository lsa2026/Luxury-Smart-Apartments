"""Actual existing ACK/READ HTTP with synthetic authenticated Root manager view."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Barrier

import pytest
from django.db import close_old_connections, connection
from django.test import Client
from django.utils import timezone

from apps.reservations import message_source_relay as relay
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_s07_attempt_http as http
from tests import test_s07_core_v2 as core_tests
from tests import test_s07_resources_v2 as resource_tests

marked, linked, isolated, flags = (
    core_tests.marked,
    core_tests.linked,
    core_tests.isolated,
    core_tests.flags,
)
source = resource_tests.source
pytestmark = pytest.mark.django_db


@pytest.mark.django_db(transaction=True)
def test_postgres_duplicate_manager_ack_race_keeps_one_expectation(marked, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("Requires actual isolated PostgreSQL source locks")
    prepared = core_tests.prepare(marked, "house_rules", monkeypatch)
    row, facts, proof, wrapper = prepared
    http.flow_for(prepared, monkeypatch)
    row.state = "held"
    row.save(update_fields=["state"])
    set_admission(wrapper, facts, proof)
    barrier = Barrier(2)

    def post():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return http.post(Client(), proof, first=True).status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: post(), range(2)))
    assert outcomes == [200, 200]
    assert WebsiteMessageExpectation.objects.count() == 1
    assert WebsiteMessageExpectation.objects.get().attempts_claimed == 0


def admission(facts, proof):
    return {
        "contract_version": "yc20-manager-message-retry-source-1",
        "admission_ref": "9" * 64,
        "state": "ready",
        "scenario": "07",
        "source_family": proof["source_family"],
        "job_sha256": proof["job_sha256"],
        "request_id": proof["request_id"],
        "binding_ref": proof["binding_ref"],
        "reservation_key": proof["reservation_key"],
        "dispatch_revision": proof["reservation_revision"],
        "recipient_ref": proof["recipient_ref"],
        "recipient_generation": 1,
        "semantic_key": facts["semantic_key"],
        "authorized_at": (timezone.now() - timedelta(seconds=1)).isoformat(),
        "expires_at": (timezone.now() + timedelta(minutes=2)).isoformat(),
        "source_evidence_ref": "synthetic-source20-manager17",
        "dispatch_allowed": False,
    }


def set_admission(wrapper, facts, proof):
    wrapper["source_provenance"] = "private_runtime_rpc_source20_manager_prepare_only"
    wrapper["manager_retry_admission"] = admission(facts, proof)


@pytest.mark.parametrize("state", ["pending", "held"])
@pytest.mark.parametrize(
    "kind", ["house_rules", "payment_link", "payment_success", "loyalty_invitation"]
)
def test_pristine_manager_bootstrap_rebuilds_current_source_before_ack_and_read(
    source, monkeypatch, client, state, kind
):
    if kind == "payment_success":
        resource_tests.pay(source)
    row = relay.WebsiteMessageRelay.objects.get(message_type=kind)
    prepared = core_tests.prepare(
        (source, source.latest_communication_event(), {kind: row}), kind, monkeypatch
    )
    row, facts, proof, wrapper = prepared
    http.flow_for(prepared, monkeypatch)
    row.state = state
    row.save(update_fields=["state"])
    set_admission(wrapper, facts, proof)
    reply = http.post(client, proof, first=True)
    assert reply.status_code == 200, reply.content
    assert reply.json()["code"] == "prepared"
    assert reply.json()["read_authorization"]["next_attempt_ordinal"] == 1
    saved = WebsiteMessageExpectation.objects.get()
    assert saved.attempts_claimed == 0 and not saved.provider_message_id
    assert saved.source_binding["s07_manager_bootstrap"]["prior_state"] == state
    row.refresh_from_db()
    assert row.state == "accepted" and row.request_id == proof["request_id"]
    repeated = http.post(client, proof, first=True)
    assert repeated.status_code == 200 and "read_authorization" in repeated.json()
    assert WebsiteMessageExpectation.objects.count() == 1
    assert WebsiteMessageExpectation.objects.get().expectation_ref == saved.expectation_ref
    core_tests.previous.export(
        "manager-bootstrap-" + kind + "-" + state,
        {
            "source_facts": facts,
            "proof": proof,
            "render_source_view": wrapper,
            "expectation_binding": saved.source_binding,
            "authorization_metadata": {
                k: v for k, v in reply.json()["read_authorization"].items() if k != "capability"
            },
        },
    )


@pytest.mark.parametrize("state", ["uncertain", "accepted", "stale", "satisfied"])
def test_other_relay_states_never_bootstrap(marked, monkeypatch, client, state):
    prepared = core_tests.prepare(marked, "house_rules", monkeypatch)
    row, facts, proof, wrapper = prepared
    http.flow_for(prepared, monkeypatch)
    row.state = state
    row.save(update_fields=["state"])
    set_admission(wrapper, facts, proof)
    assert http.post(client, proof, first=True).status_code == 409
    row.refresh_from_db()
    assert row.state == state and not WebsiteMessageExpectation.objects.exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("recipient_ref", "wrong"),
        ("request_id", None),
        ("dispatch_revision", "999"),
        ("semantic_key", "0" * 64),
        ("source_family", "lsa08"),
        ("dispatch_allowed", True),
        ("recipient_generation", True),
        ("state", "inflight"),
    ],
)
def test_mismatched_manager_evidence_rolls_back_original_held_state(
    marked, monkeypatch, client, field, value
):
    prepared = core_tests.prepare(marked, "house_rules", monkeypatch)
    row, facts, proof, wrapper = prepared
    http.flow_for(prepared, monkeypatch)
    row.state = "held"
    row.save(update_fields=["state"])
    set_admission(wrapper, facts, proof)
    wrapper["manager_retry_admission"][field] = value
    assert http.post(client, proof, first=True).status_code == 409
    row.refresh_from_db()
    assert row.state == "held" and not WebsiteMessageExpectation.objects.exists()


def test_current_financial_change_does_not_bootstrap_from_captured_snapshot(
    source, monkeypatch, client
):
    row = relay.WebsiteMessageRelay.objects.get(message_type="payment_link")
    prepared = core_tests.prepare(
        (source, source.latest_communication_event(), {"payment_link": row}),
        "payment_link",
        monkeypatch,
    )
    row, facts, proof, wrapper = prepared
    http.flow_for(prepared, monkeypatch)
    row.state = "held"
    row.save(update_fields=["state"])
    set_admission(wrapper, facts, proof)
    type(source).objects.filter(pk=source.pk).update(amount_sar=source.amount_sar + 1)
    assert http.post(client, proof, first=True).status_code == 409
    row.refresh_from_db()
    assert row.state == "held" and not WebsiteMessageExpectation.objects.exists()


def test_invalid_render_after_transition_rolls_back_without_replacing_content(
    marked, monkeypatch, client
):
    prepared = core_tests.prepare(marked, "house_rules", monkeypatch)
    row, facts, proof, wrapper = prepared
    http.flow_for(prepared, monkeypatch)
    row.state = "held"
    row.save(update_fields=["state"])
    set_admission(wrapper, facts, proof)
    wrapper["context"] = deepcopy(wrapper["context"])
    wrapper["context"]["values"]["guest_name"] = "Not current source"
    reply = http.post(client, proof, first=True)
    assert reply.status_code in {200, 409}
    assert "read_authorization" not in reply.json()
    row.refresh_from_db()
    assert row.state == "held" and not WebsiteMessageExpectation.objects.exists()


def test_expired_registry_permit_is_not_refreshed_by_manager_snapshot(source, monkeypatch, client):
    from apps.loyalty.models import JoinInvitation

    row = relay.WebsiteMessageRelay.objects.get(message_type="loyalty_invitation")
    prepared = core_tests.prepare(
        (source, source.latest_communication_event(), {"loyalty_invitation": row}),
        "loyalty_invitation",
        monkeypatch,
    )
    row, facts, proof, wrapper = prepared
    http.flow_for(prepared, monkeypatch)
    row.state = "held"
    row.save(update_fields=["state"])
    set_admission(wrapper, facts, proof)
    registry = JoinInvitation.objects.get()
    generation = registry.generation
    JoinInvitation.objects.filter(pk=registry.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert http.post(client, proof, first=True).status_code == 409
    registry.refresh_from_db()
    row.refresh_from_db()
    assert registry.generation == generation and registry.dispatched_at is None
    assert row.state == "held" and not WebsiteMessageExpectation.objects.exists()
