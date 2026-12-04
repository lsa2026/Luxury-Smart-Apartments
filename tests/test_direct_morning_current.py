import json
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import Client

from apps.notifications.direct_message_ownership import mark_new_relay
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests import test_s07_core_v2 as core_tests
from tests import test_s07_resources_v2 as resources_tests
from tests import test_s07_review_cancellation as review_tests
from tests.direct_peer_export import export

marked = core_tests.marked
linked = core_tests.linked
isolated = core_tests.isolated
flags = core_tests.flags
source = resources_tests.source
campaign = review_tests.campaign
pytestmark = pytest.mark.django_db
KEY = "a" * 64


def enable(settings):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    settings.MESSAGE_RECEIPTS_ENABLED = False
    settings.MESSAGE_SOURCE_AUTH_ENABLED = False
    settings.WEBSITE_GUEST_MESSAGE_TRANSPORT = "n8n_direct"


def read(row):
    with (
        patch("apps.reservations.message_receipts.fetch", side_effect=AssertionError("Root")),
        patch(
            "apps.reservations.website_attempts.bound_current", side_effect=AssertionError("Root")
        ),
    ):
        return Client().post(
            "/integrations/morning07/source-authorization/",
            data=json.dumps(
                {
                    "contract_version": "site01-direct-source-1",
                    "read_mode": "current",
                    "source": "morning07",
                    "business_id": str(row.pk),
                }
            ),
            content_type="application/json",
            secure=True,
            HTTP_AUTHORIZATION="Bearer " + KEY,
        )


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
def test_morning_core_current_and_retained_personal_context(marked, settings, language):
    stay, _, rows = marked
    row = rows["house_rules"]
    if stay.guest_language != language:
        core_tests.update(stay, guest_language=language)
    enable(settings)
    with transaction.atomic():
        mark_new_relay(row, "morning07", created=True)
    first = read(row)
    assert first.status_code == 200, first.content
    before = first.json()
    export("morning-core-" + language, before)
    assert before["state"] == "ready", before
    assert before["context"]["language"] == language
    assert before["facts"]["recipient_epoch"]
    assert before["facts"]["legacy_state"] == "not_attempted"
    assert before["facts"]["legacy_not_attempted"] is True
    assert "receipt_expectation" not in before["facts"]
    old_name = before["context"]["values"]["guest_name"]
    core_tests.update(stay, guest_name="Synthetic newer personal name")
    second = read(row).json()
    assert second["state"] == "ready"
    assert second["context"]["values"]["guest_name"] == old_name
    assert second["facts"]["latest_data_event_id"] != before["facts"]["latest_data_event_id"]


def test_legacy_binding_cannot_be_presented_as_pristine_direct(marked, settings):
    from django.utils import timezone

    from apps.reservations.message_receipt_models import WebsiteMessageExpectation

    _, _, rows = marked
    row = rows["house_rules"]
    enable(settings)
    with transaction.atomic():
        mark_new_relay(row, "morning07", created=True)
    WebsiteMessageExpectation.objects.create(
        relay=row,
        request_id="synthetic-old-unknown",
        prepare_ref="a" * 64,
        identity={},
        render_policy_ref="synthetic-old-policy",
        prepared_at_epoch=int(timezone.now().timestamp()),
        state="uncertain",
        attempts_claimed=1,
    )
    value = read(row).json()
    assert value["state"] == "source_changed" and not value["facts"]
    assert WebsiteMessageExpectation.objects.get(relay=row).state == "uncertain"


def test_morning_financial_resources_keep_actual_source_identity(source, settings):
    stay = source
    link = WebsiteMessageRelay.objects.get(stay_id=stay.pk, message_type="payment_link")
    enable(settings)
    with transaction.atomic():
        mark_new_relay(link, "morning07", created=True)
    response = read(link)
    assert response.status_code == 200, response.content
    value = response.json()
    export("morning-payment-link", value)
    assert value["state"] == "ready", value
    assert value["facts"]["financial_conditions_verified"] is True
    assert value["facts"]["resource_binding"]["resource_id"] == str(link.event_id)
    assert value["context"]["values"]["payment_url"]
    settings.WEBSITE_GUEST_MESSAGE_TRANSPORT = "ycloud_central"
    resources_tests.pay(stay)
    receipt = WebsiteMessageRelay.objects.get(stay_id=stay.pk, message_type="payment_success")
    # The capture path marks this freshly created resource automatically.
    assert receipt.direct_transport["owner"] == "n8n_ycloud"
    settings.WEBSITE_GUEST_MESSAGE_TRANSPORT = "n8n_direct"
    assert read(link).json()["state"] == "source_changed"
    value = read(receipt).json()
    export("morning-payment-confirmation", value)
    assert value["state"] == "ready", value
    assert value["facts"]["financial_identity"]["payment_status"] == "paid"


def test_morning_loyalty_uses_existing_registry_without_root_permit(marked, settings):
    from apps.reservations import morning07_booking_invitation as invitation

    _, _, rows = marked
    row = rows["loyalty_invitation"]
    enable(settings)
    with transaction.atomic():
        mark_new_relay(row, "morning07", created=True)
        invitation.prepare(row)
    value = read(row).json()
    export("morning-loyalty", value)
    assert value["state"] == "ready", value
    assert value["facts"]["variables"]["loyalty_url"] == (
        "https://luxurysmartapartments.com/my-bookings/rewards/"
    )
    row.refresh_from_db()
    with transaction.atomic():
        assert invitation.consume_direct(row) == "eligible"
    # This same source-owned invitation remains readable for its own n8n
    # attempt history; it cannot be consumed a second time.
    assert read(row).json()["state"] == "ready"
    with transaction.atomic():
        assert invitation.consume_direct(row) == "duplicate"
    from apps.notifications.direct_message_receipts import record_relay
    from tests.test_direct_message_result import observed, snapshot

    value = snapshot(business_id=str(row.pk))
    record_relay(value)
    saved = invitation.JoinInvitation.objects.get(pk=row.direct_transport["invitation_id"])
    assert saved.state == "unknown" and not saved.provider_id
    failed = observed(value, "failed", 20)
    record_relay(failed)
    saved.refresh_from_db()
    assert saved.state == "failed"
    sent = observed(failed, "sent", 21, "c")
    record_relay(sent)
    saved.refresh_from_db()
    assert saved.state == "accepted" and saved.provider_id == "provider-1"
    record_relay(observed(sent, "read", 22, "d"))
    record_relay(failed)
    saved.refresh_from_db()
    assert saved.state == "read" and saved.provider_id == "provider-1"


def test_guide_current_exposes_booking_basis_for_trusted_property_render(marked, settings):
    _, _, rows = marked
    row = rows["checkin_guide"]
    enable(settings)
    with transaction.atomic():
        mark_new_relay(row, "morning07", created=True)
    value = read(row).json()
    assert value["state"] == "ready", value
    export("morning-guide", value)
    assert value["facts"]["source_snapshot"]["listing_map_id"]
    assert value["facts"]["source_relay_ref"] == str(row.pk)


def test_final_cancellation_is_readable_without_implying_refund(marked, settings):
    stay, _, _ = marked
    review_tests.cancel(stay)
    row = WebsiteMessageRelay.objects.get(stay_id=stay.pk, message_type="status_cancelled")
    enable(settings)
    with transaction.atomic():
        mark_new_relay(row, "morning07", created=True)
    value = read(row).json()
    assert value["state"] == "ready", value
    assert value["facts"]["final_cancellation_verified"] is True
    assert value["facts"]["purpose"] == "booking_cancellation"
    assert "refund_verified" not in value["facts"]
    export("morning-cancellation", value)


def test_projection_wait_reuses_same_loyalty_and_consumption(marked, settings):
    import httpx

    from apps.notifications import direct_message_worker as worker
    from apps.reservations.morning07_booking_invitation import JoinInvitation
    from tests.test_direct_message_result import snapshot

    _, _, rows = marked
    row = rows["loyalty_invitation"]
    enable(settings)
    with transaction.atomic():
        mark_new_relay(row, "morning07", created=True)
    operations = []

    def n8n(request):
        body = json.loads(request.content)
        operations.append((body["business_id"], body["operation"]))
        if len(operations) == 1:
            return httpx.Response(
                409,
                json={
                    "contract_version": "yc20-direct-source-wait-1",
                    "source": "morning07",
                    "business_id": str(row.pk),
                    "reason": "source_projection_pending",
                    "claim_attempted": False,
                    "provider_post_attempted": False,
                },
            )
        return httpx.Response(202, json=snapshot(business_id=str(row.pk)))

    with httpx.Client(transport=httpx.MockTransport(n8n)) as remote:
        assert worker.forward_due(client=remote) == 1
        row.refresh_from_db()
        assert row.state == "pending" and not row.request_id
        saved = JoinInvitation.objects.get(pk=row.direct_transport["invitation_id"])
        consumed_at = saved.dispatched_at
        assert consumed_at and saved.state == "unknown"
        assert worker.forward_due(client=remote) == 1
        assert worker.forward_due(client=remote) == 0
    row.refresh_from_db()
    saved.refresh_from_db()
    assert row.state == "accepted" and "source_wait" not in row.direct_transport
    assert saved.dispatched_at == consumed_at and saved.state == "unknown"
    assert operations == [(str(row.pk), "submit"), (str(row.pk), "submit")]


def test_due_checkout_and_review_keep_slots_and_actual_families(campaign, settings, monkeypatch):
    from datetime import timedelta

    from django.utils import timezone

    stay, item = campaign
    slot = item.slots.get(step=2)
    review = WebsiteMessageRelay.objects.get(event_id=slot.pk, recipient_epoch_id__isnull=False)
    checkout = WebsiteMessageRelay.objects.get(stay_id=stay.pk, message_type="reminder_checkout")
    original = list(item.slots.values_list("pk", "job_sha256", "not_before", "expires_at"))
    enable(settings)
    with transaction.atomic():
        mark_new_relay(review, "morning07", created=True)
        mark_new_relay(checkout, "morning07", created=True)
    monkeypatch.setattr(timezone, "now", lambda: checkout.not_before + timedelta(seconds=1))
    checkout_value = read(checkout).json()
    assert checkout_value["state"] == "ready", checkout_value
    export("morning-checkout", checkout_value)
    assert checkout_value["source_locator"]["family"] == "lsa07"
    monkeypatch.setattr(timezone, "now", lambda: slot.not_before + timedelta(seconds=1))
    review_value = read(review).json()
    assert review_value["state"] == "ready", review_value
    export("morning-review", review_value)
    assert review_value["source_locator"]["family"] == "lsa07_review"
    assert review_value["facts"]["source_family"] == review_value["context"]["source_family"]
    assert list(item.slots.values_list("pk", "job_sha256", "not_before", "expires_at")) == original
