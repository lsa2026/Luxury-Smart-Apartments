"""Current Site01 contract captures and an unconnected lineage proposal.

Only disposable Django records and the existing fake Hostaway client are used.
No capability is exported with the synthetic response fixtures.
"""

import json
import os
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

import pytest
from django.db import transaction
from django.urls import reverse

from apps.reservations import morning07_communications as comms
from apps.reservations import morning07_lifecycle_candidate as candidate
from apps.reservations import morning07_payments as payments
from apps.reservations import website_financial_source_v2 as financial
from apps.reservations import website_review_source_v2 as review
from apps.reservations.morning_hostaway import record_in_hostaway
from tests import test_message_source_authorization as auth_tests
from tests import test_morning_hostaway as host_tests
from tests import test_morning_hostaway_first as host_first
from tests import test_morning_stays as morning_tests
from tests import test_website_review_source_v2 as review_tests

isolated = morning_tests.isolated
flags = host_tests.flags
record = auth_tests.record
campaign = review_tests.campaign
pytestmark = pytest.mark.django_db


def export(name, data):
    directory = os.environ.get("S07_SOURCE_FIXTURE_DIR")
    if directory:
        p = Path(directory)
        p.mkdir(parents=True, exist_ok=True)
        p.joinpath(name + ".json").write_text(
            json.dumps({"synthetic_only": True, **data}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


@pytest.fixture
def linked(settings, request):
    settings.HYPERPAY_ENVIRONMENT = "production"
    settings.MORNING07_N8N_ENABLED = True
    settings.MORNING07_PAYMENT_HANDOFF_ENABLED = True
    settings.MESSAGE_SOURCE_AUTH_ENABLED = True
    settings.MESSAGE_SOURCE_RELAY_ENABLED = False
    settings.MESSAGE_REVIEW_SOURCE_V2_ENABLED = False
    settings.WEBSITE_GUEST_MESSAGE_TRANSPORT = "ycloud_central"
    stay, remote, _ = host_first.unpaid()
    language = getattr(request.node, "callspec", None)
    stay.guest_language = language.params.get("language", "en") if language else "en"
    stay.save()
    record_in_hostaway(request=host_tests.request_for(stay), stay_id=stay.pk, client=remote)
    stay.refresh_from_db()
    return stay


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
def test_actual_get_source_and_personal_lineage_gap(linked, client, language):
    stay = linked
    event = stay.latest_communication_event()
    assert event.payload["guest_language"] == language
    basis = candidate.project(event)
    response = client.get(
        reverse("integrations:morning07_event", args=[event.pk]),
        HTTP_X_LSA_MORNING07_TOKEN=comms.event_token(event),
    )
    assert response.status_code == 200
    original_response = response.json()
    assert original_response.pop("delivery_token")
    assert original_response["booking_verified"] is True
    assert original_response["payment_verified"] is False
    assert basis["proposed_message_types"] == [*candidate.CORE, "loyalty_invitation"]
    original = event
    stay.guest_name, stay.guest_email = "Synthetic Updated Name", "updated@example.invalid"
    stay.save()
    stay.refresh_from_db()
    latest = stay.latest_communication_event()
    assert latest.pk != original.pk and latest.payload["event_type"] == "modified"
    proposed = candidate.project(latest, previous_event=original, previous_basis=basis)
    assert proposed["change"] == "personal_updated"
    assert proposed["proposed_message_types"] == []
    assert proposed["latest_update"] != proposed["dispatch_event"]
    assert proposed["dispatch_event"] == basis["dispatch_event"]
    assert proposed["booking_created"] == basis["booking_created"]
    # Current READ still treats the data update as a modification.
    changed = client.get(
        reverse("integrations:morning07_event", args=[original.pk]),
        HTTP_X_LSA_MORNING07_TOKEN=comms.event_token(original),
    ).json()
    assert changed.pop("delivery_token")
    assert changed["source_revision"] > original_response["source_revision"]
    assert changed["source_event_id"] == str(latest.pk)
    facts = auth_tests.request_source(client, ("07", stay, latest), "checkin_guide")
    assert facts.status_code == 200
    assert "predecessor_delivery_unverified" in facts.json()["blockers"]
    assert facts.json()["domain_authorized"] is False
    export(
        "current-get-and-personal-" + language,
        {
            "origin": "actual Django GET/SourceAUTH with fake Hostaway",
            "removed_sensitive_response_fields": ["delivery_token"],
            "current_initial_get": original_response,
            "current_after_personal_get": changed,
            "current_source_facts": facts.json(),
            "proposed_initial_basis": basis,
            "proposed_personal_basis": proposed,
            "proposal_is_not_live_wire_or_authority": True,
        },
    )


def test_actual_schedule_and_phone_events_keep_real_recipient_epoch(linked):
    stay = linked
    first = stay.latest_communication_event()
    basis = candidate.project(first)
    stay.starts_at += timedelta(minutes=30)
    stay.ends_at += timedelta(minutes=30)
    stay.save()
    stay.refresh_from_db()
    updated = stay.latest_communication_event()
    period = candidate.project(updated, previous_event=first, previous_basis=basis)
    assert period["proposed_message_types"] == ["status_modified"]
    assert period["recipient_epoch"] == basis["recipient_epoch"]
    stay.guest_phone = "+16502530001"
    stay.save()
    stay.refresh_from_db()
    phone = stay.latest_communication_event()
    other = candidate.project(phone, previous_event=updated, previous_basis=period)
    assert other["normalized_phone_changed"]
    assert other["recipient_epoch"]["event_id"] == str(phone.pk)
    assert "loyalty_invitation" not in other["proposed_message_types"]
    stay.guest_phone = first.payload["phone"]
    stay.save()
    stay.refresh_from_db()
    returned = stay.latest_communication_event()
    back = candidate.project(returned, previous_event=phone, previous_basis=other)
    assert back["recipient_epoch"] != basis["recipient_epoch"]
    assert back["recipient_binding_sha256"] == basis["recipient_binding_sha256"]
    assert back["loyalty_once_booking_event_id"] == str(first.pk)
    export(
        "proposed-period-phone-return",
        {"initial": basis, "period": period, "new_phone": other, "return_phone": back},
    )


def test_duplicate_and_format_only_phone_do_not_make_another_generation(linked):
    stay = linked
    first = stay.latest_communication_event()
    basis = candidate.project(first)
    stay.guest_phone = "+1 650 253 0000"
    stay.save()
    stay.refresh_from_db()
    assert stay.communication_events.count() == 1
    same = candidate.project(first, previous_event=first, previous_basis=basis)
    assert same["change"] == "duplicate" and same["proposed_message_types"] == []
    assert same["recipient_epoch"] == basis["recipient_epoch"]


def test_material_identity_or_old_cohort_cannot_be_adopted(linked):
    event = linked.latest_communication_event()
    old = deepcopy(event)
    old.revision, old.payload["source_revision"], old.payload["event_type"] = 2, 2, "modified"
    with pytest.raises(ValueError, match="no_history_adoption"):
        candidate.project(old)
    basis = candidate.project(event)
    other = deepcopy(event)
    other.payload["source"] = "dayuse08"
    with pytest.raises(ValueError, match="persisted_source"):
        candidate.project(other, previous_event=event, previous_basis=basis)


@pytest.mark.parametrize("record", ["07"], indirect=True)
def test_current_payment_is_independent_proof_but_invitation_waits_for_deliveries(record, settings):
    scenario, stay, _ = record
    type(stay.property).objects.filter(pk=stay.property_id).update(
        name_en="Synthetic Apartment", name_fr="Appartement fictif"
    )
    with transaction.atomic():
        comms.capture_event(stay.pk)
    stay.refresh_from_db()
    settings.WEBSITE_GUEST_MESSAGE_TRANSPORT = "ycloud_central"
    scenario, stay, payment = auth_tests.paid_record(record)
    settings.MESSAGE_SOURCE_V2_ENABLED = True
    facts = financial.payment_confirmation_source(payment.pk, scenario)
    assert facts.get("financial_conditions_verified") is True, facts
    assert facts["core_delivery_verified"] is False
    assert facts["domain_authorized"] is False
    assert payments.KINDS == ("payment_success", "loyalty_invitation")
    assert not payments.invitation_allowed(payment.pk, stay)
    export(
        "current-financial-independence-gap",
        {
            "facts": facts,
            "financial_kinds": list(payments.KINDS),
            "payment_verified_but_core_delivery_blocks": True,
        },
    )


@pytest.mark.parametrize("record", ["07"], indirect=True)
def test_current_permanent_review_slots_hold_after_personal_revision(campaign):
    scenario, stay, event, item = campaign
    slot = item.slots.get(step=1)
    row = review.register_slot(slot.pk)
    assert row is not None
    stable = list(item.slots.values_list("pk", "job_sha256"))
    stay.guest_email = "personal-change@example.invalid"
    stay.save()
    stay.refresh_from_db()
    assert stay.latest_communication_event().pk != event.pk
    with transaction.atomic(), pytest.raises(ValueError, match="review_current_source_changed"):
        review.facts_for_row(row)
    assert list(item.slots.values_list("pk", "job_sha256")) == stable
    assert stay.communication_revision > event.revision
    export(
        "current-review-personal-revision-gap",
        {
            "scenario": scenario,
            "campaign_id": str(item.pk),
            "slot_count": item.slots.count(),
            "original_core_event_id": str(event.pk),
            "current_core_event_id": str(stay.latest_communication_event().pk),
            "slot_identities_unchanged": True,
            "source_current_revision_blocks": True,
            "second_producer_or_reschedule": False,
        },
    )
