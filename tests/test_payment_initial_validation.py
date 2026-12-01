"""Actual Site ACK HTTP and current financial models; Root evidence is synthetic."""

import json
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from django.urls import reverse
from django.utils import timezone

from apps.payments.payment_delivery_presentation import deliveries
from apps.reservations import message_receipts as receipts
from apps.reservations import payment_initial_validation as initial
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_website_physical_attempts as base

fresh, isolated_settings, enabled = base.fresh, base.isolated_settings, base.enabled
pytestmark = pytest.mark.django_db


@pytest.fixture(params=["link", "receipt"])
def bundle(request, fresh, monkeypatch):
    row, proof = base.payment_prepared(fresh, monkeypatch, request.param)
    old_fetch = receipts.fetch
    # This is deliberately not jobSHA: production Root uses a composite RID.
    rid = "n8n20-" + "c" * 64
    proof["request_id"] = rid
    proof["binding_ref"] = sha256(
        json.dumps(
            ["n8n20", "lsa01_payment_request", row.job_sha256],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    content = old_fetch(rid, "a" * 43, content=True)
    render = old_fetch(rid, "a" * 43, render_source=True)
    content["request_id"] = render["request_id"] = rid
    history = base.packet(SimpleNamespace(request_id=rid), [], total=0)["packet"]
    value = dict(
        contract_version=initial.CONTRACT,
        proof=proof,
        prepared_content=content,
        render_source=render,
        physical_history=history,
        expires_at_epoch=int(timezone.now().timestamp()) + 60,
    )
    calls = []

    def fetch(_rid, _cap, **kwargs):
        calls.append(kwargs)
        assert _rid == rid
        if kwargs.get("initial_validation"):
            return deepcopy(value)
        if kwargs.get("physical_after") is not None:
            return deepcopy(value["physical_history"])
        if kwargs.get("content") or kwargs.get("render_source"):
            raise AssertionError("Expired active render view must not be fetched on ACK0 recovery")
        return deepcopy(value["proof"])

    monkeypatch.setattr(receipts, "fetch", fetch)
    return row, value, calls


def post(client, value):
    proof = value["proof"]
    return client.post(
        reverse("integrations:website_message_receipt"),
        data=json.dumps({"request_id": proof["request_id"], "binding_ref": proof["binding_ref"]}),
        content_type="application/json",
        HTTP_X_LSA_RECEIPT_CAPABILITY="a" * 43,
    )


def test_initial_ack_uses_one_read_and_recovers_same_binding_without_live_view(bundle, client):
    row, value, calls = bundle
    response = post(client, value)
    assert response.status_code == 200
    assert response.json()["code"] == "prepared"
    assert response.json()["read_authorization"]["next_attempt_ordinal"] == 1
    assert calls == [{"initial_validation": True}]
    prior = WebsiteMessageExpectation.objects.get()
    assert prior.attempts_claimed == 0 and not prior.provider_message_id
    # This is the actual lost ACK0 state: commit succeeded, relay response lost.
    row.refresh_from_db()
    assert row.state == "forwarding" and not row.request_id
    calls.clear()
    value["expires_at_epoch"] = 1
    recovered = post(client, value)
    assert recovered.status_code == 200
    assert recovered.json()["read_authorization"]["expectation_ref"] == str(prior.expectation_ref)
    assert not any(call.get("initial_validation") for call in calls)
    assert WebsiteMessageExpectation.objects.count() == 1


@pytest.mark.parametrize(
    "change", ["expired", "binding", "content", "context", "history", "money", "claimed", "extra"]
)
def test_bundle_tampering_or_current_money_change_cannot_commit_expectation(
    bundle,
    client,
    change,
    fresh,
    caplog,
):
    _, value, calls = bundle
    if change == "expired":
        value["expires_at_epoch"] = int(timezone.now().timestamp())
    elif change == "binding":
        value["prepared_content"]["prepare_ref"] = "c" * 64
    elif change == "content":
        value["prepared_content"]["message_input"]["variables"][0] = "tampered"
    elif change == "context":
        value["render_source"]["context"]["values"]["amount"] = "1.00"
    elif change == "history":
        # Fails at history import, after source independently creates a binding.
        # The enclosing savepoint must roll back that binding too.
        value["physical_history"]["automatic_basis"]["request_id"] = "n8n20-" + "d" * 64
    elif change == "money":
        fresh[1].status = "revoked"
        fresh[1].save(update_fields=["status"])
    elif change == "claimed":
        value["proof"]["attempts_claimed"] = 1
    else:
        value["unexpected"] = "invalid"
    assert post(client, value).status_code in {409, 503}
    assert not WebsiteMessageExpectation.objects.exists()
    assert calls == [{"initial_validation": True}]
    assert "payment_ack0 rejected stage=" in caplog.text
    assert "a" * 43 not in caplog.text and "tampered" not in caplog.text


def test_uncertain_relay_is_not_adopted(bundle):
    row, value, _ = bundle
    row.state = "uncertain"
    row.save(update_fields=["state"])
    assert not initial.candidate(value["proof"]["request_id"], value["proof"]["binding_ref"])


def test_admin_delivery_reports_ack_problem_without_changing_payment(bundle, fresh):
    row, _, _ = bundle
    row.state, row.reason = "uncertain", "ack_unverified"
    row.save(update_fields=["state", "reason"])
    payment_request = fresh[1]
    before = payment_request.status
    result = deliveries(payment_request)
    assert len(result) == 1
    assert "تعذّر تأكيد التحقق" in result[0].transport_note
    assert result[0].transport_checked_at == row.updated_at
    payment_request.refresh_from_db()
    assert payment_request.status == before


@pytest.mark.parametrize(
    "raw",
    [b'{"proof":{},"proof":{}}', b"[]", b"x" * 524289],
    ids=["duplicate", "array", "oversized"],
)
def test_bundle_fetch_rejects_ambiguous_or_oversized_json(monkeypatch, raw):
    def handler(request):
        assert request.url.path == "/v1/automation/receipts/n8n20-test/"
        assert request.url.query == b"view=initial-validation"
        assert request.headers[receipts.HEADER] == "a" * 43
        return httpx.Response(200, content=raw)

    original = httpx.Client
    monkeypatch.setattr(
        receipts.httpx,
        "Client",
        lambda **kwargs: original(
            transport=httpx.MockTransport(handler),
            **kwargs,
        ),
    )
    with pytest.raises(ValueError):
        receipts.fetch("n8n20-test", "a" * 43, initial_validation=True)
