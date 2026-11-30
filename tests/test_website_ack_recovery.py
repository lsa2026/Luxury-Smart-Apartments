import json

import pytest
from django.urls import reverse

from apps.reservations import message_receipts as receipts
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_website_physical_attempts as base

enabled, setup_extension, active, due, planned = (
    base.enabled,
    base.setup_extension,
    base.active,
    base.due,
    base.planned,
)
fresh, isolated_settings, flow = base.fresh, base.isolated_settings, base.flow
pytestmark = pytest.mark.django_db


def expire_views(monkeypatch):
    original = receipts.fetch

    def fetch(rid, cap, **view):
        if view.get("content") or view.get("render_source"):
            raise ValueError("active_source_preparation_required")
        return original(rid, cap, **view)

    monkeypatch.setattr(receipts, "fetch", fetch)


def test_first_ack_cannot_skip_independent_active_source_views(flow, client, monkeypatch):
    _, proof, _ = flow
    expire_views(monkeypatch)
    assert base.post(client, proof).status_code == 409
    assert not WebsiteMessageExpectation.objects.exists()


@pytest.mark.parametrize("change", [None, "prepare", "identity", "physical"])
@pytest.mark.parametrize("relay_state", ["accepted", "forwarding"])
def test_repeated_ack0_retains_original_pristine_expectation(
    flow, client, monkeypatch, change, relay_state
):
    row, proof, _ = flow
    assert base.post(client, proof).status_code == 200
    expire_views(monkeypatch)
    prior = WebsiteMessageExpectation.objects.get()
    row.state = relay_state
    row.request_id = proof["request_id"] if relay_state == "accepted" else ""
    row.save(update_fields=["state", "request_id"])
    if change == "prepare":
        proof["prepare_ref"] = "c" * 64
    elif change == "identity":
        proof["recipient_ref"] = "different-recipient"
    elif change == "physical":
        prior.attempts_claimed = 1
        prior.save(update_fields=["attempts_claimed"])
    response = client.post(
        reverse("integrations:website_message_receipt"),
        data=json.dumps({"request_id": proof["request_id"], "binding_ref": proof["binding_ref"]}),
        content_type="application/json",
        HTTP_X_LSA_RECEIPT_CAPABILITY="a" * 43,
    )
    assert response.status_code == (200 if change is None else 409)
    if change is None:
        assert response.json()["read_authorization"]["expectation_ref"] == str(
            prior.expectation_ref
        )
        assert response.json()["read_authorization"]["next_attempt_ordinal"] == 1
    assert WebsiteMessageExpectation.objects.count() == 1
    row.refresh_from_db()
    assert row.state == relay_state
    assert row.request_id == (proof["request_id"] if relay_state == "accepted" else "")
