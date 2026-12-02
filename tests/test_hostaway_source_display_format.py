"""Actual Site ACK/capture and retained-render compatibility for Source20's display pin."""

import pytest
from django.db import transaction
from django.utils import timezone

from apps.reservations import message_receipts as receipts
from apps.reservations import message_source_relay as relay
from apps.reservations import morning07_communications as comms
from apps.reservations import morning07_core_v2 as core
from apps.reservations import website_template_policy_v2 as policy
from apps.reservations.morning_hostaway import booking_state
from apps.reservations.references import DISPLAY_MARKER, DISPLAY_VERSION, stay_number
from tests import test_s07_core_v2 as existing
from tests import test_s07_resources_v2 as resources

marked, linked, isolated, flags = (
    existing.marked,
    existing.linked,
    existing.isolated,
    existing.flags,
)
resource_source = resources.source
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("retained", [False, True])
def test_actual_ack_keeps_prepared_am_or_accepts_same_bookings_hostaway_number(
    marked, monkeypatch, retained
):
    stay, event, _ = marked
    number = str(booking_state(stay)["reservation_id"])
    reference = "AM-" + str(stay.pk)[:8] if retained else number
    build = existing.context_for

    def context(event, facts):
        result = build(event, facts)
        result["values"]["booking_reference"] = reference
        return result

    monkeypatch.setattr(existing, "context_for", context)
    row, facts, proof, wrapper = existing.prepare(marked, "house_rules", monkeypatch)
    rid, job = proof["request_id"], row.job_sha256
    assert receipts.reconcile(row.pk, rid, "synthetic-receipt-cap") == "prepared"
    existing.update(stay, guest_name="New current synthetic name")
    fresh = core.facts(stay, job)
    selected = policy.policy_from_source(
        event,
        fresh,
        wrapper["context"],
        retained_at=proof["prepared_at_epoch"],
        now=int(timezone.now().timestamp()),
    )
    assert selected and reference in selected["message"]["variables"]
    row.refresh_from_db()
    assert receipts.WebsiteMessageExpectation.objects.get(relay=row).request_id == rid
    assert row.job_sha256 == job
    bad = {
        **wrapper["context"],
        "values": {**wrapper["context"]["values"], "booking_reference": "99999999"},
    }
    assert policy.policy_from_source(event, fresh, bad) is None


def test_capture_marker_does_not_create_revision_or_stamp_an_existing_snapshot(marked):
    stay, _, _ = marked
    # Stabilize the fixture's public-origin change before testing an idle capture.
    with transaction.atomic():
        comms.capture_event(stay.pk)
    stay.refresh_from_db()
    event = stay.latest_communication_event()
    assert event.payload[DISPLAY_MARKER] == DISPLAY_VERSION
    event.payload.pop(DISPLAY_MARKER)
    event.save(update_fields=["payload"])
    before = (stay.communication_revision, stay.communication_fingerprint)
    with transaction.atomic():
        comms.capture_event(stay.pk)
    stay.refresh_from_db()
    event.refresh_from_db()
    assert (stay.communication_revision, stay.communication_fingerprint) == before
    assert DISPLAY_MARKER not in event.payload
    assert stay.latest_communication_event().pk == event.pk


def test_format_requires_same_verified_hostaway_and_preserves_unmarked_capture(marked):
    stay, event, _ = marked
    assert stay_number(stay, "07", event.payload) == str(booking_state(stay)["reservation_id"])
    old = {k: v for k, v in event.payload.items() if k != DISPLAY_MARKER}
    assert stay_number(stay, "07", old) == "AM-" + str(stay.pk)[:8]
    with pytest.raises(ValueError):
        stay_number(stay, "07", {**event.payload, "hostaway_reservation_id": 99999999})
    with pytest.raises(ValueError):
        stay_number(stay, "07", {**event.payload, DISPLAY_MARKER: "unsupported"})


def test_bound_financial_render_retains_old_capture_after_new_personal_capture(resource_source):
    stay = resource_source
    old = stay.latest_communication_event()
    old.payload.pop(DISPLAY_MARKER)
    old.save(update_fields=["payload"])
    row = relay.WebsiteMessageRelay.objects.get(stay_id=stay.pk, message_type="payment_link")
    before = resources.snapshot(row)
    assert before["variables"]["booking_reference"].startswith("AM-")
    resources.bind(row, before)
    existing.update(stay, guest_name="Later synthetic personal data")
    after = resources.snapshot(row)
    assert after["render_source_event_id"] == str(old.pk)
    assert after["variables"]["booking_reference"] == before["variables"]["booking_reference"]
    assert after["job_sha256"] == before["job_sha256"]
