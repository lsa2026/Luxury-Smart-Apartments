"""New-cohort data-only ACK on the existing S07 relay; no Root/provider call."""

from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.reservations import message_source_relay as relay
from apps.reservations import morning07_communications as comms
from apps.reservations import morning07_source_update as update
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_s07_source_compat as baseline

isolated = baseline.isolated
flags = baseline.flags
linked = baseline.linked
pytestmark = pytest.mark.django_db


def mark(event):
    # Trusted source metadata setup only: the live capture hook is NOT changed.
    event.payload = {**event.payload, "morning_source_version": update.MARKER}
    type(event).objects.filter(pk=event.pk).update(payload=event.payload)


@pytest.fixture
def data_row(linked, settings):
    stay = linked
    first = stay.latest_communication_event()
    mark(first)
    stay.guest_name = "Synthetic Personal Update"
    stay.save()
    stay.refresh_from_db()
    event = stay.latest_communication_event()
    mark(event)
    settings.MESSAGE_SOURCE_RELAY_ENABLED = True
    settings.MESSAGE_SOURCE_V2_ENABLED = True
    settings.MESSAGE_SOURCE_CUTOVER_AT = (timezone.now() - timedelta(hours=1)).isoformat()
    row = update.register(event)
    assert row is not None
    return stay, event, row


def ack(row):
    return {
        "contract_version": "site01-source-relay-ack-2",
        "relay_ref": str(row.pk),
        "job_sha256": row.job_sha256,
        "accepted": False,
        "status": "source_updated",
        "request_id": None,
        "source_updated": True,
        "master_row_id": "00000000-0000-4000-8000-000000000073",
        "source_revision": row.revision,
    }


def test_source_update_read_is_current_scoped_and_database_read_only(data_row, client):
    stay, event, row = data_row
    assert update.key(event) == f"lsa07:{stay.pk}:source_update:{event.revision}"
    with CaptureQueriesContext(connection) as queries:
        r = client.post(
            reverse("integrations:morning07_source_authorization"),
            {"job_sha256": row.job_sha256},
            content_type="application/json",
            HTTP_X_LSA_MORNING07_TOKEN=comms.event_token(event),
        )
    assert r.status_code == 200
    facts = r.json()
    assert facts["source_message_type"] == facts["purpose"] == "source_update"
    assert facts["source_update_authorized"] is True
    assert facts["dispatch_allowed"] is facts["domain_authorized"] is False
    assert facts["message"] is facts["receipt_expectation"] is None
    assert facts["source_snapshot"]["guest_name"] == stay.guest_name
    assert facts["morning_lifecycle"]["proposed_message_types"] == []
    assert not any(
        q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for q in queries
    )
    baseline.export(
        "new-cohort-data-only-read-ack",
        {
            "source_facts": facts,
            "source_ack_exact9": ack(row),
            "candidate_trusted_marker_injected_in_fixture_only": True,
            "no_capability_exported": True,
        },
    )


def test_exact_source_updated_ack_satisfies_without_native_binding(data_row):
    _, _, row = data_row
    remote = Mock()
    remote.post.return_value.status_code = 200
    remote.post.return_value.json.return_value = ack(row)
    assert relay.forward_due(client=remote) == {"accepted": 0}
    row.refresh_from_db()
    assert row.state == "satisfied" and row.reason == "source_updated"
    assert row.request_id == "" and not WebsiteMessageExpectation.objects.exists()
    wire = remote.post.call_args.kwargs["json"]
    assert len(wire) == 12
    assert wire["source_kind"] == "core" and wire["source_message_type"] == "source_update"
    assert wire["reservation_revision"] == row.revision
    assert not {"event_token", "capability", "read_authorization"} & set(wire)
    assert relay.forward_due(client=remote) == {"accepted": 0}
    assert remote.post.call_count == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("accepted", True),
        ("request_id", "n8n20-fake"),
        ("source_updated", 1),
        ("status", "bound"),
        ("source_revision", 2),
        ("source_revision", "999"),
        ("master_row_id", "not-a-uuid"),
        ("master_row_id", "00000000-0000-0000-0000-000000000000"),
        ("relay_ref", "another"),
        ("job_sha256", "a" * 64),
    ],
)
def test_wrong_source_ack_never_becomes_guest_acceptance(data_row, field, value):
    _, _, row = data_row
    body = ack(row)
    body[field] = value
    assert update.valid_ack(row, body) is False


def test_extra_field_and_wrong_scenario_fail_closed(data_row):
    _, _, row = data_row
    body = {**ack(row), "provider_message_id": "synthetic"}
    assert not update.valid_ack(row, body)
    other = deepcopy(row)
    other.scenario = "08"
    assert not update.valid_ack(other, ack(row))


def test_no_automatic_adoption_of_older_unmarked_lineage(data_row):
    stay, event, row = data_row
    first = stay.communication_events.order_by("revision").first()
    first.payload.pop("morning_source_version")
    type(first).objects.filter(pk=first.pk).update(payload=first.payload)
    assert update.read_facts(stay, event, row.job_sha256) is None
    assert update.register(event) is None


def test_paused_configuration_never_registers_a_data_job(data_row, settings):
    _, event, _ = data_row
    settings.MESSAGE_SOURCE_RELAY_ENABLED = False
    assert update.register(event) is None
