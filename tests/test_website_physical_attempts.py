"""Existing Site HTTP, source records and synthetic Root evidence; no live IO."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.reservations import message_receipts as receipts
from apps.reservations import website_attempts as attempts
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_extension_checkout_source_v2 as extension_tests
from tests import test_payment_request_source as payment_tests
from tests import test_s07_physical_history_candidate as history_tests

setup_extension = extension_tests.setup_extension
active = extension_tests.active
due = extension_tests.due
planned = extension_tests.planned
fresh = payment_tests.fresh
isolated_settings = payment_tests.isolated_settings
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def enabled(settings):
    settings.MESSAGE_SHARED_WEBSITE_ATTEMPTS_ENABLED = True
    settings.MESSAGE_SHARED_WEBSITE_ATTEMPTS_CUTOVER_AT = "2000-01-01T00:00:00Z"
    settings.MESSAGE_SOURCE_RELAY_ENABLED = True
    settings.MESSAGE_SOURCE_CUTOVER_AT = "2000-01-01T00:00:00Z"


def packet(item, proofs, *, total, fence=None, basis="ready"):
    return {
        "after_ordinal": 0,
        "packet": {
            "contract_version": "yc19-website-receipt-history-1",
            "request_id": item.request_id,
            "attempts_claimed": total,
            "manager_basis": "known_failed",
            "automatic_basis": {
                "contract_version": "yc19-website-attempt-basis-1",
                "request_id": item.request_id,
                "state": basis,
                "basis": "known_failed",
                "total_attempts": total,
                "next_attempt_ordinal": total + 1,
                "retry_not_before": fence,
                "dispatch_allowed": False,
            },
            "proofs": proofs,
            "next_after_ordinal": None,
            "dispatch_allowed": False,
        },
    }


def physical(item, ordinal, *, total, state="failed", epoch=None):
    p = history_tests.proof(item, ordinal, total=total, state=state, epoch=epoch)
    p["receipt_evidence_ref"] = p["receipt_evidence_ref"].replace(
        "backend19:morning-", "backend19:website-"
    )
    return p


def bare(family="lsa_ext_checkout"):
    item = history_tests.binding()
    item.identity.update(
        source_family=family,
        scenario=attempts.SCOPES[family][0],
        reservation_key="90000002",
        purpose="checkout_reminder" if family == "lsa_ext_checkout" else "payment_link",
    )
    item.state = "prepared"
    item.expectation_ref = uuid4()
    item.provider_message_id = ""
    item.wamid = ""
    item.source_binding = {attempts.MARKER: attempts.VERSION}
    item.relay = SimpleNamespace(source_binding_sha256="f" * 64)
    return item


def facts(item, now):
    return {
        **item.identity,
        "source_owner_family": "website",
        "current_source_verified": True,
        "domain_authorized": True,
        "dispatch_allowed": False,
        attempts.MARKER: attempts.VERSION,
        "recipient_e164": "+966500000000",
        "recipient_generation": 1,
        "financial_conditions_verified": True,
        "source_binding_sha256": "f" * 64,
        "not_before": datetime.fromtimestamp(now - 1, UTC).isoformat(),
        "expires_at": datetime.fromtimestamp(now + 300, UTC).isoformat(),
    }


@pytest.mark.parametrize("family", attempts.SCOPES)
def test_history_keeps_distinct_physical_ids_and_stable_read_binding(family):
    item = bare(family)
    frames = [
        packet(
            item,
            [physical(item, 1, total=2, epoch=1001), physical(item, 2, total=2, epoch=1007)],
            total=2,
            fence=datetime.fromtimestamp(1012, UTC).isoformat(),
        )
    ]
    result = attempts.merge(item, frames, now_epoch=1013, website=True)
    assert set(result[attempts.HISTORY]["physical"]) == {"1", "2"}
    item.source_binding = result
    item.attempts_claimed = 2
    item.state = "failed"
    assert attempts.merge(item, frames, now_epoch=1013, website=True) == result
    auth = attempts.issue(item, facts(item, 1013), now_epoch=1013)
    assert (
        len(auth) == 12 and auth["next_attempt_ordinal"] == 3 and auth["dispatch_allowed"] is False
    )
    assert auth["header"] == attempts.SCOPES[family][1]
    assert "capability" not in json.dumps(result)


@pytest.mark.parametrize("state", ["sent", "delivered", "read", "accepted", "sending"])
def test_no_fresh_read_after_success_or_unknown(state):
    item = bare()
    p = physical(item, 1, total=1, state=state, epoch=1001)
    item.source_binding = attempts.merge(
        item, [packet(item, [p], total=1)], now_epoch=1010, website=True
    )
    item.attempts_claimed = 1
    item.state = "failed"
    assert attempts.automatic_ready(item, 1010) is False


def test_sent_then_failed_never_rearms_automatic_and_original_evidence_remains():
    item = bare()
    observations = [
        physical(item, 1, total=1, state="sent", epoch=1001),
        physical(item, 1, total=1, epoch=1002),
    ]
    result = attempts.merge(
        item, [packet(item, observations, total=1)], now_epoch=1010, website=True
    )
    item.source_binding = result
    item.attempts_claimed = 1
    item.state = "failed"
    assert len(result[attempts.HISTORY]["physical"]["1"]["observations"]) == 2
    assert attempts.automatic_ready(item, 1010) is False


def test_five_second_fence_max_three_and_incomplete_scan_fail_closed():
    item = bare()
    frames = [
        packet(
            item,
            [physical(item, 1, total=1, epoch=1001)],
            total=1,
            fence=datetime.fromtimestamp(1006, UTC).isoformat(),
        )
    ]
    item.source_binding = attempts.merge(item, frames, now_epoch=1010, website=True)
    item.attempts_claimed = 1
    item.state = "failed"
    assert not attempts.automatic_ready(item, 1005)
    assert attempts.automatic_ready(item, 1006)
    item.attempts_claimed = 3
    assert not attempts.automatic_ready(item, 1010)
    item = bare()
    with pytest.raises(ValueError):
        attempts.merge(item, [packet(item, [], total=1)], now_epoch=1010, website=True)


def post(client, proof):
    prior = WebsiteMessageExpectation.objects.filter(request_id=proof["request_id"]).first()
    body = {
        "request_id": proof["request_id"],
        **(
            {"expectation_ref": str(prior.expectation_ref)}
            if prior
            else {"binding_ref": proof["binding_ref"]}
        ),
    }
    return client.post(
        reverse("integrations:website_message_receipt"),
        data=json.dumps(body),
        content_type="application/json",
        HTTP_X_LSA_RECEIPT_CAPABILITY="a" * 43,
    )


def payment_prepared(fresh, monkeypatch, kind):
    from django.db import transaction

    from apps.reservations.website_template_policy_v2 import policy_from_source
    from apps.reservations.website_text_access_v1 import selection_identity

    reservation, request = fresh
    if kind == "receipt":
        payment_tests.paid(reservation, request)
    row = payment_tests.journal(request, kind)
    row.state = "forwarding"
    row.save(update_fields=["state"])
    with transaction.atomic():
        event, facts = payment_tests.source.facts_for_row(row)
        policy = policy_from_source(event, facts, facts["template_context"])
    proof = {
        key: facts[key]
        for key in (
            "scenario",
            "job_sha256",
            "source_event_key",
            "reservation_key",
            "reservation_revision",
            "recipient_ref",
            "purpose",
            "source_message_type",
            "language",
        )
    }
    proof.update(
        contract_version="yc19-receipt-proof-1",
        source="backend19",
        request_id="n8n20-" + "a" * 64,
        binding_ref="synthetic-binding",
        source_family="lsa01_payment_request",
        content_digest=receipts.content_digest(policy["language"], policy["message"]),
        business_sender="synthetic",
        waba_id="2075336595945655",
        phone_id="synthetic-phone",
        transport="ycloud",
        proof_stage="intake_held",
        attempts_claimed=0,
        provider_attempted=False,
        provider_message_id=None,
        wamid=None,
        state="prepared",
        delivered=False,
        receipt_evidence_ref="",
        observed_at_epoch=None,
        prepare_ref="b" * 64,
        prepared_at_epoch=int(timezone.now().timestamp()),
        attempt_count_basis="durable_claim_not_observed_post_count",
        dispatch_allowed=False,
    )
    selection_ref, pack_sha = selection_identity(policy["message"])
    content = dict(
        contract_version="yc19-prepared-content-2",
        request_id=proof["request_id"],
        prepare_ref=proof["prepare_ref"],
        prepared_at_epoch=proof["prepared_at_epoch"],
        language=policy["language"],
        message_input=policy["message"],
        content_digest=proof["content_digest"],
        selection_ref=selection_ref,
        source_pack_sha256=pack_sha,
        content_binding_basis="planned_pending_independent_source_template_verification",
        dispatch_allowed=False,
    )
    view = dict(
        contract_version="yc19-render-source-view-2",
        request_id=proof["request_id"],
        prepare_ref=proof["prepare_ref"],
        prepared_at_epoch=proof["prepared_at_epoch"],
        context=facts["template_context"],
        source_provenance="authenticated_source01_financial",
        domain_recheck_required=True,
        dispatch_allowed=False,
    )

    def fetch(_rid, _cap, *, content=False, render_source=False):
        return deepcopy(view if render_source else prepared if content else proof)

    prepared = content
    monkeypatch.setattr(receipts, "fetch", fetch)
    return row, proof


@pytest.fixture(params=["extension", "payment_link", "payment_receipt"])
def flow(request, monkeypatch):
    if request.param == "extension":
        _case, row, _facts, _context, proof, _content = request.getfixturevalue("planned")
    else:
        row, proof = payment_prepared(
            request.getfixturevalue("fresh"),
            monkeypatch,
            "receipt" if request.param == "payment_receipt" else "link",
        )
    old = receipts.fetch
    history = {"total": 0, "proofs": [], "fence": None, "broken": False}

    def fetch(rid, cap, *, content=False, render_source=False, physical_after=None):
        if physical_after is None:
            return old(rid, cap, content=content, render_source=render_source)
        if history["broken"]:
            raise TimeoutError("synthetic unavailable")
        assert physical_after == 0
        prior = SimpleNamespace(request_id=proof["request_id"])
        return packet(
            prior, deepcopy(history["proofs"]), total=history["total"], fence=history["fence"]
        )["packet"]

    monkeypatch.setattr(receipts, "fetch", fetch)
    return row, proof, history


def test_actual_ext_ack_http_refresh_and_expired_or_cross_scope_read_denied(
    flow, client, monkeypatch
):
    row, proof, history = flow
    reply = post(client, proof)
    assert reply.status_code == 200, reply.content
    auth = reply.json()["read_authorization"]

    def read(token, job):
        is_payment = row.scenario == "01"
        return client.post(
            reverse(
                "integrations:payment_request_source_authorization"
                if is_payment
                else "integrations:extension_checkout_source_authorization"
            ),
            data=json.dumps({"job_sha256": job}),
            content_type="application/json",
            **{
                "HTTP_X_LSA_PAYMENT_REQUEST_TOKEN"
                if is_payment
                else "HTTP_X_LSA_EXTENSION_TOKEN": token
            },
        )

    response = read(auth["capability"], row.job_sha256)
    assert response.status_code == 200, response.content
    assert len(response.json()["attempt_read_scope"]) == 14
    assert response.json()["attempt_read_scope"]["scenario"] == row.scenario
    assert response.json()["recipient_generation"] == 1
    assert response.json()["source_evidence_ref"].startswith("site01-website-attempt-source-1:")
    assert len(response.json()["semantic_key"]) == 64
    if os.environ.get("LSA_WEBSITE_ATTEMPT_FIXTURE_DIR"):
        path = Path(os.environ["LSA_WEBSITE_ATTEMPT_FIXTURE_DIR"])
        path.mkdir(parents=True, exist_ok=True)
        family = proof["source_family"]
        name = family + "-" + proof["purpose"]
        (path / (name + ".json")).write_text(
            json.dumps(
                {
                    "synthetic_only": True,
                    "source_head": "candidate recorded in manifest",
                    "proof0": proof,
                    "read_authorization_without_capability": {
                        k: v for k, v in auth.items() if k != "capability"
                    },
                    "capability_omitted": True,
                    "actual_source_response": response.json(),
                    "no_network_or_provider": True,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf8",
        )
    assert read(auth["capability"], "f" * 64).status_code == 404
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now + timedelta(seconds=121))
    assert read(auth["capability"], row.job_sha256).status_code == 404


def test_actual_ext_same_rid_failed_second_sent_late_read_and_duplicate(flow, client, monkeypatch):
    row, proof, history = flow
    assert post(client, proof).status_code == 200
    row.request_id = proof["request_id"]
    row.state = "accepted"
    row.save(update_fields=["request_id", "state"])
    prior = WebsiteMessageExpectation.objects.get()
    epoch = int(timezone.now().timestamp())
    first = physical(prior, 1, total=1, epoch=epoch)
    history.update(
        total=1, proofs=[first], fence=datetime.fromtimestamp(epoch + 5, UTC).isoformat()
    )
    proof.update(first)
    early = post(client, proof)
    assert early.status_code == 200, early.content
    assert "read_authorization" not in early.json()
    original_now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: original_now + timedelta(seconds=5))
    retry = post(client, proof)
    assert retry.status_code == 200, retry.content
    assert retry.json()["read_authorization"]["next_attempt_ordinal"] == 2
    first["attempts_claimed"] = 2
    second = physical(prior, 2, total=2, state="sent", epoch=epoch + 5)
    history.update(total=2, proofs=[first, second])
    proof.update(second)
    sent = post(client, proof)
    assert sent.status_code == 200, sent.content
    assert "read_authorization" not in sent.json()
    prior.refresh_from_db()
    assert prior.state == "sent" and prior.attempts_claimed == 2
    snapshot = deepcopy(prior.source_binding)
    assert post(client, proof).status_code == 200
    prior.refresh_from_db()
    assert prior.source_binding == snapshot
    first_read = physical(prior, 1, total=2, state="read", epoch=epoch + 5)
    history["proofs"].append(first_read)
    proof.update(first_read)
    assert post(client, proof).status_code == 200
    prior.refresh_from_db()
    assert prior.state == "read"
    assert len(prior.source_binding[attempts.HISTORY]["physical"]["1"]["observations"]) == 2


def test_actual_missing_history_returns_retry_only_without_corrupting_prior(flow, client):
    row, proof, history = flow
    assert post(client, proof).status_code == 200
    prior = WebsiteMessageExpectation.objects.get()
    before = deepcopy(prior.source_binding)
    history["broken"] = True
    reply = post(client, proof)
    assert reply.status_code == 503
    prior.refresh_from_db()
    assert prior.source_binding == before


def test_pause_and_old_expectation_never_adopt_or_fall_back(flow, client, settings):
    row, proof, history = flow
    assert post(client, proof).status_code == 200
    prior = WebsiteMessageExpectation.objects.get()
    assert attempts.active(prior)
    settings.MESSAGE_SHARED_WEBSITE_ATTEMPTS_ENABLED = False
    assert attempts.selected(row) is True
    assert "read_authorization" not in post(client, proof).json()
    prior.source_binding = {}
    prior.save(update_fields=["source_binding"])
    settings.MESSAGE_SHARED_WEBSITE_ATTEMPTS_ENABLED = True
    assert attempts.selected(row) is False


def fail_first(flow, client, monkeypatch):
    row, proof, history = flow
    assert post(client, proof).status_code == 200
    row.request_id = proof["request_id"]
    row.state = "accepted"
    row.save(update_fields=["request_id", "state"])
    prior = WebsiteMessageExpectation.objects.get()
    now = timezone.now()
    epoch = int(now.timestamp())
    failed = physical(prior, 1, total=1, epoch=epoch)
    history.update(
        total=1, proofs=[failed], fence=datetime.fromtimestamp(epoch + 5, UTC).isoformat()
    )
    proof.update(failed)
    assert post(client, proof).status_code == 200
    monkeypatch.setattr(timezone, "now", lambda: now + timedelta(seconds=5))
    return row, proof, history


@pytest.mark.parametrize("outcome", ["bound", "timeout"])
def test_existing_worker_wake_is_once_per_known_failure_and_never_resets_row(
    flow, client, monkeypatch, outcome
):
    from apps.reservations.website_retry_wake import forward_due

    row, proof, history = fail_first(flow, client, monkeypatch)
    remote = Mock()
    if outcome == "timeout":
        remote.post.side_effect = TimeoutError("synthetic")
    else:
        remote.post.return_value.status_code = 200
        remote.post.return_value.json.return_value = {
            "contract_version": "site01-source-relay-ack-2",
            "relay_ref": str(row.pk),
            "job_sha256": row.job_sha256,
            "request_id": proof["request_id"],
            "accepted": True,
            "status": "bound",
        }
    assert forward_due(client=remote) == 1
    assert forward_due(client=remote) == 0
    assert remote.post.call_count == 1
    row.refresh_from_db()
    assert row.state == "accepted" and row.request_id == proof["request_id"]
    prior = WebsiteMessageExpectation.objects.get()
    wake = prior.source_binding["website_retry_wakes"]["2"]
    assert wake["state"] == ("forwarded" if outcome == "bound" else "unknown")
    assert "capability" not in json.dumps(prior.source_binding)
    assert len(remote.post.call_args.kwargs["json"]) == 12
    assert "attempt_ordinal" not in remote.post.call_args.kwargs["json"]
    assert post(client, proof).status_code == 200
    assert forward_due(client=remote) == 0


def test_financial_fingerprint_and_final_money_state_remain_current(flow, client):
    row, proof, history = flow
    if row.scenario != "01":
        pytest.skip("Financial resource only")
    assert post(client, proof).status_code == 200
    prior = WebsiteMessageExpectation.objects.get()
    binding = deepcopy(attempts.immutable_binding(prior))
    assert payment_tests.source.digest2(binding) == row.source_binding_sha256
    prior.source_binding["delivery_id"] = "different-resource"
    prior.save(update_fields=["source_binding"])
    assert post(client, proof).status_code == 409
    prior.source_binding = {**binding, attempts.MARKER: attempts.VERSION}
    prior.save(update_fields=["source_binding"])
    request = row.payment_request_delivery.request
    request.status = "revoked"
    request.save(update_fields=["status"])
    reply = post(client, proof)
    assert reply.status_code == 200 and "read_authorization" not in reply.json()


def test_second_unknown_is_not_presented_as_previous_known_failure(flow, client, monkeypatch):
    row, proof, history = fail_first(flow, client, monkeypatch)
    prior = WebsiteMessageExpectation.objects.get()
    first = history["proofs"][0]
    first["attempts_claimed"] = 2
    second = physical(prior, 2, total=2, state="accepted", epoch=int(timezone.now().timestamp()))
    history.update(total=2, proofs=[first, second])
    proof.update(second)
    reply = post(client, proof)
    assert reply.status_code == 200 and "read_authorization" not in reply.json()
    prior.refresh_from_db()
    assert prior.state == "uncertain"
    assert prior.source_binding["website_wake_pending"] is False
    if row.scenario == "01":
        row.payment_request_delivery.refresh_from_db()
        assert row.payment_request_delivery.status == "uncertain"


def test_old_cutover_does_not_mark_unbound_existing_resource(flow, settings):
    row, proof, history = flow
    settings.MESSAGE_SHARED_WEBSITE_ATTEMPTS_CUTOVER_AT = (
        timezone.now() + timedelta(seconds=1)
    ).isoformat()
    assert attempts.selected(row) is False
    settings.MESSAGE_SHARED_WEBSITE_ATTEMPTS_CUTOVER_AT = row.source_occurred_at.isoformat()
    assert attempts.selected(row) is True


def test_pause_cannot_reenable_the_legacy_initial_read_capability(flow, client, settings):
    row, proof, history = flow
    if row.scenario == "01":
        capability = payment_tests.source.read_capability(row)
        path = "integrations:payment_request_source_authorization"
        header = "HTTP_X_LSA_PAYMENT_REQUEST_TOKEN"
    else:
        from apps.reservations.models import StayExtensionEvent

        extension = StayExtensionEvent.objects.get(pk=row.event_id).extension
        capability = extension_tests.ext.read_capability(row, extension)
        path = "integrations:extension_checkout_source_authorization"
        header = "HTTP_X_LSA_EXTENSION_TOKEN"
    assert post(client, proof).status_code == 200
    settings.MESSAGE_SHARED_WEBSITE_ATTEMPTS_ENABLED = False
    result = client.post(
        reverse(path),
        data=json.dumps({"job_sha256": row.job_sha256}),
        content_type="application/json",
        **{header: capability},
    )
    assert result.status_code == 404


@pytest.mark.django_db(transaction=True)
def test_concurrent_receipt_import_retains_one_wake_and_one_logical_binding(
    flow, client, monkeypatch
):
    if connection.vendor != "postgresql":
        pytest.skip("Real PostgreSQL row locks")
    row, proof, history = fail_first(flow, client, monkeypatch)
    gate = Barrier(2)

    def read(_):
        close_old_connections()
        try:
            gate.wait(timeout=10)
            return post(Client(), proof).status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(read, range(2))) == [200, 200]
    assert WebsiteMessageExpectation.objects.count() == 1
    prior = WebsiteMessageExpectation.objects.get()
    assert prior.attempts_claimed == 1
    assert list(prior.source_binding["website_retry_wakes"]) == ["2"]
    assert len(prior.source_binding[attempts.HISTORY]["physical"]["1"]["observations"]) == 1
