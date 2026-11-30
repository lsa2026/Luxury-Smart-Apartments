"""Actual Site READ/relay/ACK with synthetic source and mocked Root GET only."""

import json
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.loyalty.models import JoinInvitation
from apps.reservations import message_receipts as receipts
from apps.reservations import message_source_authorization as authority
from apps.reservations import message_source_relay as relay
from apps.reservations import morning07_booking_invitation as invitation
from apps.reservations import morning07_communications as comms
from apps.reservations import morning07_core_v2 as core
from apps.reservations import morning07_payments as payments
from apps.reservations import website_loyalty_source_v2 as paid_loyalty
from apps.reservations import website_template_policy_v2 as policy
from apps.reservations import website_template_selector_v2 as selector
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_s07_source_compat as previous

linked = previous.linked
isolated = previous.isolated
flags = previous.flags
pytestmark = pytest.mark.django_db
CASES = json.loads(
    (Path(__file__).parent / "fixtures/source-v2/selector-parity.json").read_text(encoding="utf8")
)["cases"]


@pytest.fixture
def marked(linked, settings, monkeypatch):
    stay = linked
    event = stay.latest_communication_event()
    event.payload["morning_source_version"] = "unified-morning-2"
    event.save(update_fields=["payload"])
    settings.MESSAGE_SOURCE_RELAY_ENABLED = True
    settings.MESSAGE_SOURCE_V2_ENABLED = True
    settings.MESSAGE_SOURCE_CUTOVER_AT = (event.created_at - timedelta(seconds=1)).isoformat()
    settings.MESSAGE_RECEIPTS_ENABLED = True
    settings.SITE_BASE_URL = "https://luxurysmartapartments.com"
    settings.MORNING07_UNIFIED_SOURCE_ENABLED = True
    monkeypatch.setattr(invitation, "ready", lambda: True)
    # The isolated fixture already guards live HTTP. Stacking a monkeypatch
    # over its context patch can restore that mock after the context exits and
    # leak it into unrelated MockTransport tests in a full-suite run.
    with transaction.atomic():
        rows = core.register(event)
    assert len(rows) == 4
    return stay, event, {row.message_type: row for row in rows}


def update(stay, **changes):
    for name, value in changes.items():
        setattr(stay, name, value)
    stay.save()
    stay.refresh_from_db()
    event = stay.latest_communication_event()
    event.payload["morning_source_version"] = "unified-morning-2"
    event.save(update_fields=["payload"])
    return event


def context_for(event, facts):
    case = next(
        c
        for c in CASES
        if c["facts"]["scenario"] == "07"
        and c["language"] == facts["language"]
        and c["facts"]["source_message_type"] == "status_new"
    )
    context = deepcopy(case["context"])
    context.update({k: facts[k] for k in selector.IDENTITY if k != "source_family"})
    context.update(
        source_family="lsa07",
        recipient_ref=facts["recipient_ref"],
        recipient_binding_sha256=authority.sha(
            facts["reservation_key"] + ":" + facts["recipient_e164"]
        ),
        not_before=facts["not_before"],
        expires_at=facts["expires_at"],
        language=facts["language"],
        render_source_event_id=facts["render_source_event_id"],
    )
    if facts["source_message_type"] == "loyalty_invitation":
        context["values"] = deepcopy(facts["variables"])
        context["loyalty_identity"] = deepcopy(facts["loyalty_identity"])
    else:
        context["values"].update(core.variables(event, facts))
    return context


def prepare(marked, kind, monkeypatch):
    stay, event, rows = marked
    row = rows[kind]
    row.state = "forwarding"
    row.save(update_fields=["state"])
    with transaction.atomic(), paid_loyalty.source_lock():
        paid_loyalty.prepare_for_relay(row)
        event, facts = relay.current_event(row)
    family = (
        "lsa07_review"
        if kind.startswith("review_followup_")
        else "lsa07_payment_link"
        if kind == "payment_link"
        else "lsa07_payment"
        if kind == "payment_success"
        else "lsa07"
    )
    context = (
        {**facts["template_context"], "source_family": family}
        if kind in {"payment_link", "payment_success"}
        else context_for(event, facts)
    )
    if kind.startswith("review_followup_"):
        from apps.reservations import website_review_source_v2 as review
        from tests.test_website_review_source_v2 import packet

        slot = review.WebsiteReviewSlot.objects.select_related("campaign").get(pk=row.event_id)
        context = review.compose_review_context(
            facts, facts["template_context"], packet(facts, slot.campaign)
        )
    at = int(timezone.now().timestamp())
    selected = policy.policy_from_source(event, facts, context, retained_at=at, now=at)
    assert selected is not None, facts
    rid = "n8n20-" + "7" * 64
    proof = {
        **{k: facts[k] for k in receipts.IDENTITY_FIELDS if k in facts},
        "request_id": rid,
        "binding_ref": "synthetic-core-binding",
        "source_family": family,
        "business_sender": "synthetic-sender",
        "waba_id": "2075336595945655",
        "phone_id": "synthetic-phone",
        "content_digest": receipts.content_digest(selected["language"], selected["message"]),
        "contract_version": "yc19-receipt-proof-1",
        "source": "backend19",
        "transport": "ycloud",
        "dispatch_allowed": False,
        "attempt_count_basis": "durable_claim_not_observed_post_count",
        "proof_stage": "intake_held",
        "attempts_claimed": 0,
        "provider_attempted": False,
        "provider_message_id": None,
        "wamid": None,
        "state": "prepared",
        "delivered": False,
        "receipt_evidence_ref": "",
        "observed_at_epoch": None,
        "prepare_ref": "a" * 64,
        "prepared_at_epoch": at,
    }
    selection_ref, pack = __import__(
        "apps.reservations.website_text_access_v1", fromlist=["selection_identity"]
    ).selection_identity(selected["message"])
    planned = {
        "contract_version": "yc19-prepared-content-2",
        "request_id": rid,
        "prepare_ref": proof["prepare_ref"],
        "prepared_at_epoch": at,
        "language": selected["language"],
        "message_input": selected["message"],
        "content_digest": proof["content_digest"],
        "selection_ref": selection_ref,
        "source_pack_sha256": pack,
        "content_binding_basis": "planned_pending_independent_source_template_verification",
        "dispatch_allowed": False,
    }
    wrapper = {
        "contract_version": "yc19-render-source-view-2",
        "request_id": rid,
        "prepare_ref": proof["prepare_ref"],
        "prepared_at_epoch": at,
        "context": context,
        "source_provenance": "authenticated_source01_review+private_runtime_rpc_review_policy20"
        if kind.startswith("review_followup_")
        else "authenticated_source01_financial"
        if kind in {"payment_link", "payment_success"}
        else "private_runtime_rpc_source20",
        "domain_recheck_required": True,
        "dispatch_allowed": False,
    }

    def fetch(*args, content=False, render_source=False, physical_after=None):
        if physical_after is not None:
            observation = deepcopy(proof)
            if proof["attempts_claimed"]:
                observation["receipt_evidence_ref"] = (
                    f"backend19:morning-original:1:{proof['request_id']}:synthetic-signed-"
                    + proof["state"]
                )
            return {
                "contract_version": "yc19-morning-receipt-history-1",
                "request_id": proof["request_id"],
                "attempts_claimed": proof["attempts_claimed"],
                "manager_basis": "known_failed",
                "automatic_basis": {
                    "contract_version": "yc19-morning-attempt-basis-1",
                    "request_id": proof["request_id"],
                    "state": "ready",
                    "basis": "known_failed",
                    "total_attempts": proof["attempts_claimed"],
                    "next_attempt_ordinal": proof["attempts_claimed"] + 1,
                    "retry_not_before": None,
                    "dispatch_allowed": False,
                },
                "proofs": [observation] if proof["attempts_claimed"] else [],
                "next_after_ordinal": None,
                "dispatch_allowed": False,
            }
        return deepcopy(wrapper if render_source else planned if content else proof)

    monkeypatch.setattr(receipts, "fetch", fetch)
    return row, facts, proof, wrapper


@pytest.mark.parametrize("kind", ["status_new", "house_rules", "checkin_guide"])
def test_independent_read_is_readonly_without_other_message_success(marked, client, kind):
    stay, event, rows = marked
    with CaptureQueriesContext(connection) as queries:
        response = client.post(
            reverse("integrations:morning07_source_authorization"),
            data=json.dumps({"job_sha256": rows[kind].job_sha256}),
            content_type="application/json",
            HTTP_X_LSA_MORNING07_TOKEN=comms.event_token(event),
        )
    assert response.status_code == 200
    facts = response.json()
    assert facts["domain_authorized"] is True and facts["dispatch_allowed"] is False
    assert facts["legacy_state"] == "not_attempted"
    assert not any(
        q["sql"].lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"} for q in queries
    )
    assert not WebsiteMessageExpectation.objects.exists() and not JoinInvitation.objects.exists()


@pytest.mark.parametrize(
    "kind", ["status_new", "house_rules", "checkin_guide", "loyalty_invitation"]
)
@pytest.mark.parametrize("language", ["ar", "en", "fr"])
def test_actual_independent_ack_retains_site_snapshot_across_personal_update(
    marked, monkeypatch, kind, language
):
    row, facts, proof, wrapper = prepare(marked, kind, monkeypatch)
    stay, original, _ = marked
    current = update(
        stay,
        guest_name="Synthetic Changed Name",
        guest_email="later@example.invalid",
        guest_language="fr" if language != "fr" else "ar",
    )
    assert current.pk != original.pk
    assert receipts.reconcile(row.pk, proof["request_id"], "synthetic-receipt-cap") == "prepared"
    saved = WebsiteMessageExpectation.objects.get()
    assert (
        saved.attempts_claimed == 0 and saved.identity["content_digest"] == proof["content_digest"]
    )
    assert saved.source_binding["render_source_event_id"] == str(original.pk)
    retained = core.facts(stay, row.job_sha256)
    assert retained["render_source_event_id"] == str(original.pk)
    assert retained["trusted_render_variables"]["guest_name"] == original.payload["guest_name"]
    assert retained["latest_data_event_id"] == str(current.pk)
    assert retained["source_snapshot"]["guest_name"] == current.payload["guest_name"]
    assert retained["source_snapshot"]["guest_email"] == current.payload["guest_email"]
    assert retained["source_snapshot"]["source_event_id"] == str(current.pk)
    assert retained["source_snapshot"]["booking_verified"] is True
    assert retained["source_snapshot"]["hostaway_reservation_id"]
    assert retained["reservation_revision"] == str(original.revision)
    assert receipts.reconcile(row.pk, proof["request_id"], "synthetic-receipt-cap") == "prepared"
    assert WebsiteMessageExpectation.objects.count() == 1
    if kind == "loyalty_invitation":
        row = JoinInvitation.objects.get()
        assert row.state == "unknown" and row.dispatched_at and not row.provider_id
        assert core.register(current) == []  # No new personal or loyalty message.
    previous.export(
        "core-v2-read-ack-" + kind + "-" + language,
        {
            "source_contract": "yc20-s07-core-identity-2",
            "source_facts_before": facts,
            "render_source_context": wrapper["context"],
            "proof_before_claim": proof,
            "expectation_source_binding": saved.source_binding,
            "after_personal_facts": retained,
            "origin": "actual Site READ/selector/ACK with mocked Root GET; no HTTP/provider",
        },
    )


def test_loyalty_delivery_projects_registry_without_another_permit(marked, monkeypatch):
    row, facts, proof, wrapper = prepare(marked, "loyalty_invitation", monkeypatch)
    assert receipts.reconcile(row.pk, proof["request_id"], "synthetic-receipt-cap") == "prepared"
    proof.update(
        attempts_claimed=1,
        proof_stage="attempt_claimed",
        provider_attempted=True,
        provider_message_id="synthetic-provider",
        wamid="synthetic-wamid",
        state="delivered",
        delivered=True,
        receipt_evidence_ref="synthetic-signed-delivery",
        observed_at_epoch=int(timezone.now().timestamp()),
    )
    assert receipts.reconcile(row.pk, proof["request_id"], "synthetic-receipt-cap") == "delivered"
    stored = JoinInvitation.objects.get()
    assert stored.state == "delivered" and stored.provider_id == "synthetic-provider"
    with paid_loyalty.source_lock():
        paid_loyalty.prepare_for_relay(row)
    stored.refresh_from_db()
    assert stored.generation == 1 and JoinInvitation.objects.count() == 1


@pytest.mark.parametrize("change", ["phone", "window", "bad_pin", "claimed"])
def test_current_guards_and_real_source_pin_cannot_be_bypassed(marked, monkeypatch, change):
    row, facts, proof, wrapper = prepare(marked, "house_rules", monkeypatch)
    stay, _, _ = marked
    if change == "phone":
        update(stay, guest_phone="+16502530001")
    elif change == "window":
        update(stay, ends_at=stay.ends_at + timedelta(minutes=30))
    elif change == "bad_pin":
        wrapper["context"]["render_source_event_id"] = "00000000-0000-4000-8000-000000000099"
    else:
        proof.update(attempts_claimed=1, proof_stage="attempt_claimed")
    try:
        assert receipts.reconcile(row.pk, proof["request_id"], "synthetic-receipt-cap") == "held"
    except (ValueError, authority.SOURCES["07"][1].DoesNotExist):
        pass
    assert not WebsiteMessageExpectation.objects.exists()


def test_real_phone_epoch_has_new_jobs_and_semantics_but_one_loyalty(marked):
    stay, first, rows = marked
    old = {k: core.facts(stay, r.job_sha256) for k, r in rows.items()}
    current = update(stay, guest_phone="+16502530001")
    with transaction.atomic():
        new = core.register(current)
    assert {r.message_type for r in new} == {"status_new", "house_rules", "checkin_guide"}
    for row in new:
        facts = core.facts(stay, row.job_sha256)
        assert facts["semantic_key"] != old[row.message_type]["semantic_key"]
        assert facts["job_sha256"] != rows[row.message_type].job_sha256
        assert core.facts(stay, rows[row.message_type].job_sha256) is None
    assert relay.WebsiteMessageRelay.objects.filter(message_type="loyalty_invitation").count() == 1


def test_new_invitation_is_nonfinancial_and_old_paid_authority_fenced(marked, monkeypatch):
    stay, event, rows = marked
    facts = core.facts(stay, rows["loyalty_invitation"].job_sha256)
    assert stay.paid_at is None and facts["loyalty_source_eligible"] is True
    assert facts["domain_authorized"] is False  # READ never claims.
    with transaction.atomic(), paid_loyalty.source_lock():
        paid_loyalty.prepare_for_relay(rows["loyalty_invitation"])
    assert JoinInvitation.objects.count() == 1
    facts = core.facts(stay, rows["loyalty_invitation"].job_sha256)
    assert (
        facts["domain_authorized"] is True
        and facts["loyalty_identity"]["loyalty_url_expires_at"] is None
    )
    assert "payment_verified" not in facts
    assert payments.kinds_for(stay) == ("payment_success",)
    assert payments.invitation_allowed(event.pk, stay) is False
    relay.register_event(event, "07")
    assert relay.WebsiteMessageRelay.objects.count() == 4  # no legacy job branch.


@pytest.mark.parametrize("old_state", ["claimed", "unknown", "accepted", "delivered"])
def test_old_registry_claim_is_not_adopted_or_rewritten(marked, old_state):
    stay, event, rows = marked
    with paid_loyalty.source_lock():
        from apps.loyalty import invitation_registry as registry

        _, old = registry.claim(
            key=f"morning07:{stay.pk}",
            phone=stay.guest_phone,
            email=stay.guest_email,
            customer_id=None,
            language=stay.guest_language,
            event_id="old-paid-invitation",
            source="morning07",
            origin="website",
            channel="ycloud",
        )
        before = old.event_key
        old.state = old_state
        if old_state != "claimed":
            old.dispatched_at = timezone.now()
            old.provider_id = "synthetic-old-provider"
        old.save()
        paid_loyalty.prepare_for_relay(rows["loyalty_invitation"])
    old.refresh_from_db()
    assert old.event_key == before and old.generation == 1
    assert old.state == old_state
    assert core.facts(stay, rows["loyalty_invitation"].job_sha256)["domain_authorized"] is False


@pytest.mark.parametrize("guard", ["STOP", "cancelled", "expired", "unverified"])
def test_current_source_guards_stay_effective(marked, monkeypatch, guard):
    stay, _, rows = marked
    if guard == "STOP":
        monkeypatch.setattr(authority, "projected_consent", lambda *a: {"revoked": True})
        assert core.facts(stay, rows["house_rules"].job_sha256)["domain_authorized"] is False
    else:
        if guard == "cancelled":
            type(stay).objects.filter(pk=stay.pk).update(status="cancelled")
        elif guard == "expired":
            monkeypatch.setattr(timezone, "now", lambda: stay.ends_at + timedelta(seconds=1))
        else:
            monkeypatch.setattr(comms, "admitted", lambda *a: False)
        stay.refresh_from_db()
        assert core.facts(stay, rows["house_rules"].job_sha256) is None
    assert not WebsiteMessageExpectation.objects.exists()


def test_source20_frozen_identity_samples_use_exact_source_formula():
    from hashlib import sha256
    from uuid import UUID

    root = Path(__file__).parent / "fixtures/s07/CORE-IDENTITY-FIXTURES.json"
    samples = json.loads(root.read_text(encoding="utf8"))
    for sample in [*samples["initial"], samples["period"], samples["return_phone"]]:
        sid = UUID(sample["reservation_key"].removeprefix("morning07:"))
        raw, event_id = sample["source_message_type"], sample["source_slot_event_id"]
        assert core.key(sid, raw, event_id) == sample["job_key"]
        assert authority.sha(sample["job_key"]) == sample["job_sha256"]
        body = [
            "site01-morning07-message-slot-2",
            sample["reservation_key"],
            sample["purpose"],
            event_id,
        ]
        assert (
            sha256(json.dumps(body, separators=(",", ":")).encode()).hexdigest()
            == sample["semantic_key"]
        )


def test_verified_paid_event_still_cannot_produce_old_invitation_for_marked_cohort(marked):
    from apps.reservations.models import MorningOfflineReceipt

    stay, _, _ = marked
    at = timezone.now()
    MorningOfflineReceipt.objects.create(
        stay=stay,
        amount=stay.amount_sar,
        method="cash",
        received_at=at,
        recorded_by=stay.created_by,
    )
    type(stay).objects.filter(pk=stay.pk).update(status="paid", paid_at=at)
    stay.refresh_from_db()
    with transaction.atomic():
        event = payments.capture_payment(stay.pk)
    assert event is not None
    assert paid_loyalty.source(event.pk, "07")["reason"] == "morning_booking_invitation_owned"
    assert not relay.WebsiteMessageRelay.objects.filter(
        financial=True, message_type="loyalty_invitation"
    ).exists()
    assert not event.deliveries.filter(message_type="loyalty_invitation").exists()


@pytest.mark.parametrize("bad_pin", ["not-a-uuid", "00000000-0000-4000-8000-000000000099"])
def test_invalid_retained_context_fails_closed_without_exception(marked, monkeypatch, bad_pin):
    row, facts, proof, wrapper = prepare(marked, "house_rules", monkeypatch)
    wrapper["context"]["render_source_event_id"] = bad_pin
    event = marked[0].communication_events.get(pk=row.event_id)
    assert policy.policy_from_source(event, facts, wrapper["context"]) is None
    assert not WebsiteMessageExpectation.objects.exists()


def test_original_slot_read_token_keeps_dispatch_identity_after_personal_data_change(
    marked, client
):
    stay, first, rows = marked
    job = rows["house_rules"].job_sha256
    current = update(stay, guest_name="Synthetic Personal Name")

    def read():
        return client.post(
            reverse("integrations:morning07_source_authorization"),
            data=json.dumps({"job_sha256": job}),
            content_type="application/json",
            HTTP_X_LSA_MORNING07_TOKEN=comms.event_token(first),
        )

    reply = read()
    assert reply.status_code == 200
    facts = reply.json()
    assert facts["reservation_revision"] == "1"
    assert facts["source_event_key"] == f"website:07:core:{first.pk}"
    assert facts["latest_data_event_id"] == str(current.pk)
    assert facts["source_snapshot"]["source_event_id"] == str(current.pk)
    assert facts["source_snapshot"]["guest_name"] == current.payload["guest_name"]
    assert facts["domain_authorized"] is True
    assert "no-store" in reply["Cache-Control"] and reply["Referrer-Policy"] == "no-referrer"
    update(stay, guest_phone="+16502530001")
    assert read().status_code == 404  # The prior recipient slot is never rebound.
