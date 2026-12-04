import json
from unittest.mock import patch

import httpx
import pytest
from django.test import Client

from apps.reservations import message_source_relay as relay
from apps.reservations import morning07_source_update as projection
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_s07_capture_and_pg as capture
from tests import test_s07_core_v2 as core
from tests.direct_peer_export import export
from tests.test_direct_message_result import snapshot
from tests.test_s07_source_update import ack

isolated, flags = capture.isolated, capture.flags
pytestmark = pytest.mark.django_db
KEY = "a" * 64
HTTP_REQUEST = httpx.Client.request


@pytest.fixture
def created(isolated, flags, settings, monkeypatch):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    monkeypatch.setattr("apps.reservations.morning07_booking_invitation.ready", lambda: True)
    return capture.create(settings, True)[0]


def current(row):
    from apps.reservations.models import MorningCommunicationEvent
    from apps.reservations.morning07_communications import event_token

    event = MorningCommunicationEvent.objects.get(pk=row.event_id)
    response = Client().post(
        "/integrations/morning07/source-authorization/",
        {"job_sha256": row.job_sha256},
        content_type="application/json",
        secure=True,
        HTTP_X_LSA_MORNING07_TOKEN=event_token(event),
    )
    assert response.status_code == 200, response.content
    return response.json()


def test_actual_new_capture_persists_before_thin_message(created):
    stay = created
    row = relay.WebsiteMessageRelay.objects.get(stay_id=stay.pk, message_type="source_update")
    facts = current(row)
    assert facts["direct_projection_version"] == projection.PROJECTION
    assert facts["morning_lifecycle"]["proposed_message_types"]
    assert facts["source_update_authorized"] is True
    assert facts["domain_authorized"] is facts["dispatch_allowed"] is False
    assert facts["message"] is facts["receipt_expectation"] is None
    export("projection-new", {"facts": facts, "ack": ack(row)})
    operations = []

    def n8n(request):
        body = json.loads(request.content)
        if request.url.path.endswith("lsa07-morning-stay-v1"):
            operations.append("persist")
            assert len(body) == 12 and body["source_message_type"] == "source_update"
            assert body["relay_ref"] == str(row.pk) and body["job_sha256"] == row.job_sha256
            export("projection-envelope", body)
            return httpx.Response(200, json=ack(row))
        operations.append("submit")
        assert operations[0] == "persist" and len(body) == 4
        assert body["business_id"] != str(row.pk)
        return httpx.Response(202, json=snapshot(business_id=body["business_id"]))

    with (
        patch("apps.reservations.message_receipts.fetch", side_effect=AssertionError("Root")),
        httpx.Client(transport=httpx.MockTransport(n8n)) as remote,
    ):
        # Restore request only on this MockTransport instance. The source
        # fixture's global no-live-network guard remains in place everywhere else.
        remote.request = HTTP_REQUEST.__get__(remote, httpx.Client)
        outcome = relay.forward_due(client=remote)
        assert projection.forward_direct_due(client=remote) == 0
    row.refresh_from_db()
    assert outcome == {"accepted": 0, "direct_projections": 1, "direct_processed": 1}
    assert row.state == "satisfied" and not row.request_id
    assert operations == ["persist", "submit"]
    assert not WebsiteMessageExpectation.objects.exists()


def test_data_projection_never_accepts_guest_transport_result(created):
    from apps.notifications.direct_message_receipts import record_relay

    row = relay.WebsiteMessageRelay.objects.get(stay_id=created.pk, message_type="source_update")
    with pytest.raises(ValueError, match="owner_mismatch"):
        record_relay(snapshot(business_id=str(row.pk)))
    row.refresh_from_db()
    assert row.state == "pending" and not row.request_id


def test_lost_data_ack_repeats_only_idempotent_projection_same_uuid(created):
    row = relay.WebsiteMessageRelay.objects.get(stay_id=created.pk, message_type="source_update")
    frames = []

    def main(request):
        body = json.loads(request.content)
        frames.append(body)
        assert request.url.path.endswith("lsa07-morning-stay-v1")
        if len(frames) == 1:
            raise httpx.ReadTimeout("Synthetic ACK lost after data persistence")
        return httpx.Response(200, json=ack(row))

    with httpx.Client(transport=httpx.MockTransport(main)) as remote:
        remote.request = HTTP_REQUEST.__get__(remote, httpx.Client)
        assert projection.forward_direct_due(client=remote) == 1
        row.refresh_from_db()
        assert row.state == "pending" and row.reason == "direct_projection_ack_unverified"
        assert projection.forward_direct_due(client=remote) == 1
    row.refresh_from_db()
    assert frames[0] == frames[1] and row.state == "satisfied"
    assert row.direct_transport["projection_attempts"] == 2 and not row.request_id
    assert not WebsiteMessageExpectation.objects.exists()


def test_projection_crash_fence_can_resume_without_guest_dispatch(created):
    row = relay.WebsiteMessageRelay.objects.get(stay_id=created.pk, message_type="source_update")
    row.state = "forwarding"
    row.direct_transport["projection_attempts"] = 1
    row.save(update_fields=["state", "direct_transport"])
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=ack(row)))
    ) as remote:
        remote.request = HTTP_REQUEST.__get__(remote, httpx.Client)
        assert projection.forward_direct_due(client=remote) == 1
    row.refresh_from_db()
    assert row.state == "satisfied" and not row.request_id
    assert row.direct_transport["projection_attempts"] == 2


def test_current_personal_projection_does_not_create_new_guest_slots(created):
    stay = created
    before = list(
        relay.WebsiteMessageRelay.objects.exclude(message_type="source_update").values_list(
            "pk", "job_sha256"
        )
    )
    event = core.update(stay, guest_name="Synthetic direct personal change")
    row = relay.WebsiteMessageRelay.objects.get(event_id=event.pk, message_type="source_update")
    facts = current(row)
    assert facts["source_snapshot"]["guest_name"] == stay.guest_name
    assert facts["morning_lifecycle"]["proposed_message_types"] == []
    assert before == list(
        relay.WebsiteMessageRelay.objects.exclude(message_type="source_update").values_list(
            "pk", "job_sha256"
        )
    )
    export("projection-personal", {"facts": facts, "ack": ack(row)})


def test_retired_guest_source_keeps_main_data_projection_readable(created, settings):
    from apps.reservations.morning07_communications import event_token

    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = "2020-01-01T00:00:00Z"
    row = relay.WebsiteMessageRelay.objects.get(stay_id=created.pk, message_type="source_update")
    assert current(row)["source_update_authorized"] is True
    guest = relay.WebsiteMessageRelay.objects.get(stay_id=created.pk, message_type="house_rules")
    event = created.latest_communication_event()
    response = Client().post(
        "/integrations/morning07/source-authorization/",
        {"job_sha256": guest.job_sha256},
        content_type="application/json",
        secure=True,
        HTTP_X_LSA_MORNING07_TOKEN=event_token(event),
    )
    assert response.status_code == 409 and response.json()["code"] == "legacy_transport_retired"


def test_new_projection_during_cutover_pause_keeps_direct_ownership(created, settings):
    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = "2020-01-01T00:00:00Z"
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    event = core.update(created, guest_name="Synthetic update while sending is paused")
    assert event.payload["direct_message_transport_version"] == projection.DIRECT
    row = relay.WebsiteMessageRelay.objects.get(event_id=event.pk, message_type="source_update")
    assert row.direct_transport["owner"] == "n8n_ycloud"
    assert projection.forward_direct_due() == 0


def test_enabling_direct_never_stamps_or_adopts_existing_new_event(isolated, flags, settings):
    stay = capture.create(settings, True)[0]
    event = stay.latest_communication_event()
    assert "direct_message_transport_version" not in event.payload
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    assert projection.register(event) is None
    event.refresh_from_db()
    assert "direct_message_transport_version" not in event.payload
