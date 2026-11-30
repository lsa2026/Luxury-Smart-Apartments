from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import transaction
from django.utils import timezone

from apps.reservations import message_source_relay as relay
from apps.reservations import morning07_core_v2 as core
from apps.reservations import morning_hostaway
from apps.reservations import website_review_source_v2 as reviews
from apps.reservations.review_source_models import WebsiteReviewCampaign
from tests import test_s07_core_v2 as core_tests
from tests import test_s07_resources_v2 as resources_tests

source, marked, linked, isolated, flags = (
    resources_tests.source,
    resources_tests.marked,
    resources_tests.linked,
    resources_tests.isolated,
    resources_tests.flags,
)
pytestmark = pytest.mark.django_db


@pytest.fixture
def campaign(source, settings):
    settings.MESSAGE_REVIEW_SOURCE_V2_ENABLED = True
    settings.MESSAGE_REVIEW_SOURCE_CUTOVER_AT = settings.MESSAGE_SOURCE_CUTOVER_AT
    resources_tests.pay(source)
    item = WebsiteReviewCampaign.objects.get(scenario="07", stay_id=source.pk)
    assert item.slots.count() == 3
    assert (
        relay.WebsiteMessageRelay.objects.filter(
            message_type__startswith="review_followup_"
        ).count()
        == 3
    )
    return source, item


def facts(slot):
    row = relay.WebsiteMessageRelay.objects.get(event_id=slot.pk, recipient_epoch_id__isnull=False)
    with transaction.atomic():
        event, result = reviews.facts_for_row(row)
    return row, result


def test_review_step_is_independent_and_personal_update_keeps_three_slots(campaign, monkeypatch):
    stay, item = campaign
    original = list(item.slots.values_list("pk", "job_sha256", "not_before", "expires_at"))
    slot = item.slots.get(step=2)
    now = slot.not_before + timedelta(seconds=2)
    monkeypatch.setattr(timezone, "now", lambda: now)
    row, before = facts(slot)
    assert before["domain_authorized"] is True
    # Source data change is captured while stay still ongoing, then read at due.
    early = stay.ends_at - timedelta(hours=2)
    monkeypatch.setattr(timezone, "now", lambda: early)
    core_tests.update(
        stay, guest_name="Synthetic Personal Change", guest_email="changed@example.invalid"
    )
    monkeypatch.setattr(timezone, "now", lambda: now)
    _, after = facts(slot)
    assert after["job_sha256"] == before["job_sha256"]
    assert after["review_scope"] == before["review_scope"]
    assert after["source_snapshot"]["guest_name"] == stay.guest_name
    assert after["source_snapshot"]["source_event_id"] == after["latest_data_event_id"]
    assert after["source_snapshot"]["booking_verified"] is True
    assert after["source_snapshot"]["payment_verified"] is True
    assert list(item.slots.values_list("pk", "job_sha256", "not_before", "expires_at")) == original
    core_tests.previous.export("resource-review-personal", {"before": before, "after": after})


def test_new_phone_redirects_only_unsent_review_presentation(campaign, monkeypatch):
    stay, item = campaign
    slot = item.slots.get(step=1)
    original = relay.WebsiteMessageRelay.objects.get(event_id=slot.pk)
    core_tests.update(stay, guest_phone="+16502530001")
    new = relay.WebsiteMessageRelay.objects.get(
        event_id=slot.pk, recipient_epoch_id=stay.latest_communication_event().pk
    )
    assert new.event_id == original.event_id and new.job_sha256 != original.job_sha256
    assert WebsiteReviewCampaign.objects.count() == 1 and item.slots.count() == 3
    monkeypatch.setattr(timezone, "now", lambda: slot.not_before + timedelta(seconds=1))
    with transaction.atomic():
        _, current = reviews.facts_for_row(new)
        with pytest.raises(ValueError):
            reviews.facts_for_row(original)
    assert current["domain_authorized"] is True
    core_tests.previous.export(
        "resource-review-phone", {"current": current, "original_slot_id": str(slot.pk)}
    )


@pytest.mark.parametrize("state", ["sent", "read", "uncertain"])
def test_sent_closed_or_unknown_review_is_not_reopened_by_phone_copy(campaign, monkeypatch, state):
    stay, item = campaign
    slot = item.slots.get(step=1)
    row = relay.WebsiteMessageRelay.objects.get(event_id=slot.pk)
    monkeypatch.setattr(timezone, "now", lambda: slot.not_before + timedelta(seconds=1))
    before = facts(slot)[1]
    old = resources_tests.bind(row, before, state=state, claims=1)
    early = stay.ends_at - timedelta(hours=2)
    monkeypatch.setattr(timezone, "now", lambda: early)
    core_tests.update(stay, guest_phone="+16502530001")
    assert relay.WebsiteMessageRelay.objects.filter(event_id=slot.pk).count() == 1
    old.refresh_from_db()
    assert old.state == state and slot.not_before == item.slots.get(step=1).not_before


def cancel(stay):
    request = morning_hostaway._request(stay).payload
    operation = morning_hostaway.booking_state(stay)
    operation.update(
        arrival_date=request["arrivalDate"],
        departure_date=request["departureDate"],
        amount_sar=str(stay.amount_sar),
        actor_id=stay.created_by_id,
        requested_at=(timezone.now() - timedelta(minutes=2)).isoformat(),
        recorded_at=(timezone.now() - timedelta(minutes=1)).isoformat(),
    )
    morning_hostaway._write_state(stay, operation)
    values = dict(
        listing_map_id=stay.property.hostaway_listing_map_id,
        source=morning_hostaway.PROVIDER,
        check_in=date.fromisoformat(operation["arrival_date"]),
        check_out=date.fromisoformat(operation["departure_date"]),
        status="confirmed",
    )
    remote = Mock()
    remote.get_reservation.return_value = SimpleNamespace(**values)
    remote.cancel_morning_reservation.return_value = SimpleNamespace(
        **(values | {"status": "cancelled"})
    )
    return morning_hostaway.cancel_linked_stay(stay.pk, client=remote)


def test_final_cancel_dispatch_uses_original_verified_event_without_refund(source):
    stay = cancel(source)
    event = stay.latest_communication_event()
    row = relay.WebsiteMessageRelay.objects.get(message_type="status_cancelled")
    result = core.facts(stay, row.job_sha256)
    assert result["purpose"] == "booking_cancellation" and result["domain_authorized"] is True
    assert (
        result["final_cancellation_verified"] is True and result["current_source_cancelled"] is True
    )
    assert result["source_event_key"] == f"website:07:core:{event.pk}"
    assert result["source_occurred_at"] == event.created_at.isoformat()
    assert "refund" not in result and stay.paid_at is None and stay.attempts.count() == 0
    first_job = row.job_sha256
    later = core_tests.update(stay, guest_name="Synthetic Cancelled Personal Change")
    assert later.pk != event.pk
    assert relay.WebsiteMessageRelay.objects.filter(message_type="status_cancelled").count() == 1
    assert core.facts(stay, first_job)["source_event_key"] == f"website:07:core:{event.pk}"
    core_tests.previous.export(
        "core-cancellation", {"source_facts": result, "actual_event_id": str(event.pk)}
    )


def test_cancel_request_without_confirmed_provider_state_cannot_authorize_notice(source):
    core_tests.update(source, status="cancelled")
    row = relay.WebsiteMessageRelay.objects.get(message_type="status_cancelled")
    result = core.facts(source, row.job_sha256)
    assert result["domain_authorized"] is False and result["final_cancellation_verified"] is None


def test_cancelled_message_ack_uses_existing_approved_template_and_zero_claim(source, monkeypatch):
    from apps.reservations import message_receipts as receipts

    stay = cancel(source)
    event = stay.latest_communication_event()
    row = relay.WebsiteMessageRelay.objects.get(message_type="status_cancelled")
    row, facts, proof, wrapper = core_tests.prepare(
        (stay, event, {"status_cancelled": row}), "status_cancelled", monkeypatch
    )
    assert receipts.reconcile(row.pk, proof["request_id"], "synthetic-cap") == "prepared"
    assert facts["final_cancellation_verified"] is True
    core_tests.previous.export(
        "core-cancellation-ACK",
        {"source_facts": facts, "context": wrapper["context"], "proof": proof},
    )


def test_review_http_scope_and_original_slot_ack(campaign, monkeypatch, client):
    import json

    from django.urls import reverse

    from tests.test_s07_attempt_http import post

    stay, item = campaign
    slot = item.slots.get(step=1)
    monkeypatch.setattr(timezone, "now", lambda: slot.not_before + timedelta(seconds=1))
    row = relay.WebsiteMessageRelay.objects.get(event_id=slot.pk)
    kind = row.message_type
    row, facts, proof, wrapper = core_tests.prepare(
        (stay, stay.latest_communication_event(), {kind: row}), kind, monkeypatch
    )
    response = post(client, proof, first=True)
    assert response.status_code == 200, response.content
    auth = response.json()["read_authorization"]
    result = client.post(
        reverse("integrations:morning07_review_source_authorization"),
        data=json.dumps({"job_sha256": row.job_sha256}),
        content_type="application/json",
        HTTP_X_LSA_MORNING07_TOKEN=auth["capability"],
    )
    assert result.status_code == 200, result.content
    assert len(result.json()["attempt_read_scope"]) == 14
    slot.refresh_from_db()
    assert slot.expectation_id == proof["request_id"]
    assert (
        slot.basis["presentations"][facts["recipient_epoch"]["event_id"]]["request_id"]
        == proof["request_id"]
    )
    core_tests.previous.export(
        "http-scope-review",
        {
            "source_response": result.json(),
            "authorization_metadata": {k: v for k, v in auth.items() if k != "capability"},
            "root_context": wrapper["context"],
        },
    )


def test_same_bound_review_sent_then_failed_has_read_only_manager_path_without_auto_reopen(
    campaign, monkeypatch, client
):
    import json

    from django.urls import reverse

    from apps.reservations import morning07_retry_wake as wakes
    from apps.reservations import morning07_review_v2 as marked_reviews
    from apps.reservations.message_receipt_models import WebsiteMessageExpectation
    from tests import test_s07_attempt_http as http
    from tests.test_website_review_source_v2 import packet

    stay, item = campaign
    slot = item.slots.get(step=1)
    monkeypatch.setattr(timezone, "now", lambda: slot.not_before + timedelta(seconds=1))
    row = relay.WebsiteMessageRelay.objects.get(event_id=slot.pk)
    prepared = core_tests.prepare(
        (stay, stay.latest_communication_event(), {row.message_type: row}),
        row.message_type,
        monkeypatch,
    )
    row, _, proof, wrapper = prepared
    _, _, history = http.flow_for(prepared, monkeypatch)
    assert http.post(client, proof, first=True).status_code == 200
    first = http.physical(proof, 1, 1, "sent", original=True)
    failed = http.physical(proof, 1, 1, "failed", original=True)
    failed["observed_at_epoch"] += 1
    proof.update(failed)
    history.update(total=1, proofs=[first, failed])
    reply = http.post(client, proof)
    assert reply.status_code == 200 and "read_authorization" in reply.json()
    auth = reply.json()["read_authorization"]
    current = client.post(
        reverse("integrations:morning07_review_source_authorization"),
        data=json.dumps({"job_sha256": row.job_sha256}),
        content_type="application/json",
        HTTP_X_LSA_MORNING07_TOKEN=auth["capability"],
    )
    assert current.status_code == 200
    assert current.json()["attempt_read_scope"]["next_attempt_ordinal"] == 2
    assert current.json()["dispatch_allowed"] is False
    saved = WebsiteMessageExpectation.objects.get()
    assert saved.source_binding["s07_attempt_history"]["any_signed_sent"] is True
    assert saved.source_binding["s07_wake_pending"] is False
    assert wakes.forward_due() == 0
    assert marked_reviews.closed_or_unknown(slot) is True
    assert marked_reviews.register(slot, stay) is None
    assert item.slots.count() == 3 and WebsiteMessageExpectation.objects.count() == 1
    # The actual external policy remains a separate fresh veto, not a Site flag.
    for control in ("paused", "owner_confirmed_completed"):
        blocked = packet(current.json(), item)
        blocked["history"][control] = True
        with pytest.raises(ValueError):
            reviews.compose_review_context(
                current.json(), current.json()["template_context"], blocked
            )
    core_tests.previous.export(
        "review-failed-sent-manager-read-only",
        {
            "facts": current.json(),
            "history": saved.source_binding["s07_attempt_history"],
            "google_policy_veto_preserved": True,
            "auto_wake": False,
            "slot_count": 3,
        },
    )
    late = http.physical(proof, 1, 1, "read", original=True)
    late["observed_at_epoch"] += 2
    proof.update(late)
    history["proofs"].append(late)
    final = http.post(client, proof)
    assert final.status_code == 200 and "read_authorization" not in final.json()
    assert WebsiteMessageExpectation.objects.get().state == "read"
