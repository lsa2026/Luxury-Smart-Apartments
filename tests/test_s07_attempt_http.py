"""Existing HTTP boundaries with actual source records and synthetic Root pages."""

import json
from copy import deepcopy
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.reservations import message_receipts as receipts
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_s07_core_v2 as core_tests

marked = core_tests.marked
linked = core_tests.linked
isolated = core_tests.isolated
flags = core_tests.flags
pytestmark = pytest.mark.django_db


@pytest.fixture
def flow(marked, monkeypatch):
    return flow_for(core_tests.prepare(marked, "house_rules", monkeypatch), monkeypatch)


def flow_for(prepared, monkeypatch):
    row, facts, proof, wrapper = prepared
    old_fetch = receipts.fetch
    history = {"proofs": [], "total": 0, "calls": [], "broken": False}

    def fetch(rid, cap, *, content=False, render_source=False, physical_after=None):
        if physical_after is None:
            return old_fetch(rid, cap, content=content, render_source=render_source)
        history["calls"].append(physical_after)
        if history["broken"]:
            raise TimeoutError("synthetic transport failure")
        return {
            "contract_version": "yc19-morning-receipt-history-1",
            "request_id": proof["request_id"],
            "attempts_claimed": history["total"],
            "manager_basis": "known_failed",
            "automatic_basis": {
                "contract_version": "yc19-morning-attempt-basis-1",
                "request_id": proof["request_id"],
                "state": "ready",
                "basis": "known_failed",
                "total_attempts": history["total"],
                "next_attempt_ordinal": history["total"] + 1,
                "retry_not_before": None,
                "dispatch_allowed": False,
            },
            "proofs": deepcopy(history["proofs"]),
            "next_after_ordinal": None,
            "dispatch_allowed": False,
        }

    monkeypatch.setattr(receipts, "fetch", fetch)
    return row, proof, history


def post(client, proof, *, first=False):
    body = {"request_id": proof["request_id"]}
    if first:
        body["binding_ref"] = proof["binding_ref"]
    else:
        body["expectation_ref"] = str(WebsiteMessageExpectation.objects.get().expectation_ref)
    return client.post(
        reverse("integrations:website_message_receipt"),
        data=json.dumps(body),
        content_type="application/json",
        HTTP_X_LSA_RECEIPT_CAPABILITY="a" * 43,
    )


def physical(proof, ordinal, total, state, *, original=False):
    result = deepcopy(proof)
    ref = (
        f"backend19:morning-original:1:{proof['request_id']}"
        if original
        else f"backend19:morning-physical:{ordinal}:{ordinal:064x}"
    )
    result.update(
        proof_stage="attempt_claimed",
        attempts_claimed=total,
        provider_attempted=True,
        provider_message_id=f"synthetic-pid-{ordinal}",
        wamid=f"synthetic-wamid-{ordinal}",
        state=state,
        delivered=state in {"delivered", "read"},
        observed_at_epoch=int(timezone.now().timestamp()),
        receipt_evidence_ref=ref + ":signed-" + state,
    )
    return result


def read(client, data, job):
    return client.post(
        reverse("integrations:morning07_source_authorization"),
        data=json.dumps({"job_sha256": job}),
        content_type="application/json",
        HTTP_X_LSA_MORNING07_TOKEN=data["capability"],
    )


def test_initial_ack_issues_scoped_ephemeral_read_only_authorization(flow, client):
    row, proof, history = flow
    reply = post(client, proof, first=True)
    assert reply.status_code == 200, reply.content
    auth = reply.json()["read_authorization"]
    assert (
        len(auth) == 12 and auth["next_attempt_ordinal"] == 1 and auth["dispatch_allowed"] is False
    )
    source = read(client, auth, row.job_sha256)
    assert source.status_code == 200, source.content
    assert len(source.json()["attempt_read_scope"]) == 14
    assert source.json()["attempt_read_scope"]["request_id"] == proof["request_id"]
    assert auth["capability"] not in json.dumps(
        list(WebsiteMessageExpectation.objects.values()), default=str
    )
    assert history["calls"] == [0]
    assert "no-store" in reply["Cache-Control"]
    core_tests.previous.export(
        "http-scope-core",
        {
            "source_response": source.json(),
            "authorization_metadata": {k: v for k, v in auth.items() if k != "capability"},
        },
    )


def test_known_failure_refresh_keeps_logical_binding_and_uses_actual_total(flow, client):
    row, proof, history = flow
    original = post(client, proof, first=True).json()["read_authorization"]
    first = physical(proof, 1, 1, "failed", original=True)
    proof.update(first)
    history.update(total=1, proofs=[first])
    reply = post(client, proof)
    assert reply.status_code == 200, reply.content
    auth = reply.json()["read_authorization"]
    assert auth["next_attempt_ordinal"] == 2
    assert (
        auth["request_id"] == original["request_id"]
        and auth["prepare_ref"] == original["prepare_ref"]
    )
    assert auth["content_digest"] == original["content_digest"]
    saved = WebsiteMessageExpectation.objects.get()
    assert saved.state == "failed" and saved.attempts_claimed == 1
    assert history["calls"] == [0, 0]
    assert read(client, original, row.job_sha256).status_code == 404
    current = read(client, auth, row.job_sha256)
    assert current.status_code == 200
    assert current.json()["legacy_state"] == "failed"
    core_tests.previous.export(
        "failed-own-history-source",
        {"facts": current.json(), "history": saved.source_binding["s07_attempt_history"]},
    )


def test_failed_flag_without_complete_authenticated_history_remains_unknown(flow, client):
    row, proof, _ = flow
    assert post(client, proof, first=True).status_code == 200
    WebsiteMessageExpectation.objects.update(state="failed", attempts_claimed=1)
    stay = core_tests.comms.MorningStay.objects.get(pk=row.stay_id)
    facts = core_tests.core.facts(stay, row.job_sha256)
    assert facts["legacy_state"] == "unknown"


@pytest.mark.parametrize("state", ["accepted", "sent", "delivered", "read"])
def test_unresolved_or_signed_success_never_mints_next_read_authorization(flow, client, state):
    _, proof, history = flow
    post(client, proof, first=True)
    one = physical(proof, 1, 1, state, original=True)
    proof.update(one)
    history.update(total=1, proofs=[one])
    reply = post(client, proof)
    assert reply.status_code == 200, reply.content
    assert "read_authorization" not in reply.json()
    assert WebsiteMessageExpectation.objects.get().attempts_claimed == 1


def test_late_read_on_old_physical_overrides_second_failure_and_preserves_both(flow, client):
    row, proof, history = flow
    auth = post(client, proof, first=True).json()["read_authorization"]
    one = physical(proof, 1, 2, "failed", original=True)
    late = physical(proof, 1, 2, "read", original=True)
    two = physical(proof, 2, 2, "failed")
    proof.update(two)
    history.update(total=2, proofs=[one, late, two])
    reply = post(client, proof)
    assert reply.status_code == 200, reply.content
    saved = WebsiteMessageExpectation.objects.get()
    assert saved.state == "read" and saved.attempts_claimed == 2
    assert len(saved.source_binding["s07_attempt_history"]["physical"]["1"]["observations"]) == 2
    assert len(saved.source_binding["s07_attempt_history"]["physical"]) == 2
    assert "read_authorization" not in reply.json()
    assert read(client, auth, row.job_sha256).status_code == 404


def test_incomplete_history_is_retry_only_without_token_or_reset(flow, client):
    _, proof, history = flow
    post(client, proof, first=True)
    history["broken"] = True
    reply = post(client, proof)
    assert reply.status_code == 503
    assert reply.json() == {
        "error": "receipt_scan_incomplete",
        "retry_only": True,
        "dispatch_allowed": False,
    }
    assert WebsiteMessageExpectation.objects.get().attempts_claimed == 0


def test_expired_token_and_mismatched_job_are_rejected(flow, client, monkeypatch):
    row, proof, _ = flow
    auth = post(client, proof, first=True).json()["read_authorization"]
    assert read(client, auth, "f" * 64).status_code == 404
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now + timedelta(seconds=121))
    assert read(client, auth, row.job_sha256).status_code == 404


def test_receipt_never_accepts_a_read_capability_as_import_authority(flow, client):
    _, proof, _ = flow
    auth = post(client, proof, first=True).json()["read_authorization"]
    reply = client.post(
        reverse("integrations:website_message_receipt"),
        data=json.dumps(
            {"request_id": proof["request_id"], "expectation_ref": auth["expectation_ref"]}
        ),
        content_type="application/json",
        HTTP_X_LSA_RECEIPT_CAPABILITY=auth["capability"],
    )
    assert reply.status_code == 409


@pytest.mark.parametrize("previous_sent", [False, True])
def test_existing_read_survives_own_sending_claim_race_but_not_unknown_post(
    flow, client, previous_sent
):
    row, proof, history = flow
    auth = post(client, proof, first=True).json()["read_authorization"]
    prior = []
    ordinal = 1
    if previous_sent:
        sent = physical(proof, 1, 1, "sent", original=True)
        failed = physical(proof, 1, 1, "failed", original=True)
        proof.update(failed)
        history.update(total=1, proofs=[sent, failed])
        auth = post(client, proof).json()["read_authorization"]
        prior = [{**sent, "attempts_claimed": 2}, {**failed, "attempts_claimed": 2}]
        ordinal = 2
    sending = physical(proof, ordinal, ordinal, "sending", original=not previous_sent)
    sending.update(
        provider_message_id=None,
        wamid=None,
        provider_attempted=None,
        observed_at_epoch=None,
        receipt_evidence_ref=(
            f"backend19:morning-physical:2:{2:064x}"
            if previous_sent
            else f"backend19:morning-original:1:{proof['request_id']}"
        ),
    )
    proof.update(sending)
    history.update(total=ordinal, proofs=prior + [sending])
    result = post(client, proof)
    assert "read_authorization" not in result.json()
    assert read(client, auth, row.job_sha256).status_code == 200
    proof["state"] = "uncertain"
    history["proofs"] = prior + [dict(proof)]
    assert "read_authorization" not in post(client, proof).json()
    assert read(client, auth, row.job_sha256).status_code == 404
