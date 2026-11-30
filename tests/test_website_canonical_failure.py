"""Root canonical known HTTP/prePOST outcome is not a signed provider event."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.reservations import message_receipts as receipts
from apps.reservations import website_attempts as attempts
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


def test_root_fractional_second_fence_is_never_rounded_early():
    item = base.bare()
    item.prepared_at_epoch = 1000
    proof = base.physical(item, 1, total=1, state="unknown")
    proof.update(
        provider_message_id=None, wamid=None, observed_at_epoch=None, provider_attempted=None
    )
    frame = base.packet(item, [proof], total=1, fence="1970-01-01T00:16:45.200000Z")
    frame["packet"]["automatic_basis"]["basis"] = "known_failure"
    item.source_binding = attempts.merge(item, [frame], now_epoch=1010, website=True)
    item.attempts_claimed, item.state = 1, "uncertain"
    assert attempts.retry_not_before(item) == 1006
    assert not attempts.automatic_ready(item, 1005)
    assert attempts.automatic_ready(item, 1006)


def known_http(flow, client, monkeypatch, *, basis, total=1):
    _, proof, history = flow
    assert base.post(client, proof).status_code == 200
    prior = WebsiteMessageExpectation.objects.get()
    h = []
    for ordinal in range(1, total + 1):
        p = base.physical(prior, ordinal, total=total, state="unknown")
        p.update(
            provider_message_id=None, wamid=None, provider_attempted=None, observed_at_epoch=None
        )
        p["receipt_evidence_ref"] = ":".join(p["receipt_evidence_ref"].split(":")[:4])
        h.append(p)
    history.update(
        total=total,
        proofs=h,
        fence=datetime.fromtimestamp(prior.prepared_at_epoch + 5, UTC).isoformat(),
    )
    proof.update(h[-1])
    old = receipts.fetch

    def fetch(rid, cap, **view):
        value = old(rid, cap, **view)
        if view.get("physical_after") is not None:
            value["automatic_basis"].update(
                basis=basis,
                state="exhausted" if total == 3 else "ready",
                next_attempt_ordinal=None if total == 3 else total + 1,
            )
        return value

    monkeypatch.setattr(receipts, "fetch", fetch)
    return prior, proof


@pytest.mark.parametrize("basis", ["known_failure", "known_prepost_failure", "reconcile_required"])
def test_canonical_known_failure_read_uses_root_fence_without_inventing_signed_failure(
    flow, client, monkeypatch, basis
):
    prior, proof = known_http(flow, client, monkeypatch, basis=basis)
    allowed = basis != "reconcile_required"
    with patch.object(base.payment_tests.source, "alert") as alert:
        response = base.post(client, proof)
        assert response.status_code == 200
        assert "read_authorization" not in response.json()  # Five seconds have not elapsed.
        if allowed:
            alert.assert_not_called()
    current = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: current + timedelta(seconds=5))
    response = base.post(client, proof)
    assert response.status_code == 200
    assert ("read_authorization" in response.json()) is allowed
    if allowed:
        assert response.json()["read_authorization"]["next_attempt_ordinal"] == 2
    prior.refresh_from_db()
    history = prior.source_binding[attempts.HISTORY]
    assert prior.state == "uncertain" and history["current_state"] == "unknown"
    assert all(
        o["state"] != "failed" for p in history["physical"].values() for o in p["observations"]
    )
    assert prior.source_binding["website_wake_pending"] is allowed


def test_third_canonical_http_failure_only_enqueues_notice_not_a_fourth_attempt(
    flow, client, monkeypatch
):
    prior, proof = known_http(flow, client, monkeypatch, basis="known_failure", total=3)
    response = base.post(client, proof)
    assert response.status_code == 200 and "read_authorization" not in response.json()
    prior.refresh_from_db()
    assert prior.attempts_claimed == 3 and prior.state == "uncertain"
    assert prior.source_binding["website_notice_pending"] is True
    assert prior.source_binding["website_wake_pending"] is False
