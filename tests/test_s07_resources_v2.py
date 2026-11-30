"""Source-owned resources, independent message gates, unchanged financial proof."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.reservations import message_source_relay as relay
from apps.reservations import morning07_payments as payments
from apps.reservations import morning07_resources_v2 as resources
from apps.reservations import morning_stays as domain
from apps.reservations import website_financial_source_v2 as financial
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from apps.reservations.models import MorningOfflineReceipt
from tests import test_s07_core_v2 as core_tests

marked, linked, isolated, flags = (
    core_tests.marked,
    core_tests.linked,
    core_tests.isolated,
    core_tests.flags,
)
pytestmark = pytest.mark.django_db


@pytest.fixture
def source(marked, settings, monkeypatch):
    stay, _, _ = marked
    type(stay.property).objects.filter(pk=stay.property_id).update(
        name_en="Synthetic Apartment", name_fr="Appartement fictif"
    )
    stay.refresh_from_db()
    settings.HYPERPAY_ENABLED = True
    monkeypatch.setattr(domain, "verify_window", lambda *a, **k: None)
    with transaction.atomic():
        resources.register_financial(stay)
        resources.register_checkout(stay)
    return stay


def pay(stay):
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
    return event


def snapshot(row):
    with transaction.atomic():
        result = relay.current_event(row)
    assert result is not None
    return result[1]


def bind(row, facts, *, state="prepared", claims=0):
    token = uuid4().hex * 2
    return WebsiteMessageExpectation.objects.create(
        request_id="n8n20-" + token,
        relay=row,
        prepare_ref=token,
        prepared_at_epoch=int(timezone.now().timestamp()),
        render_policy_ref="synthetic",
        identity={
            k: v
            for k, v in {
                **facts,
                "source_family": "lsa07_payment_link"
                if row.message_type == "payment_link"
                else "lsa07_payment",
                "binding_ref": "synthetic",
                "request_id": "n8n20-" + token,
                "content_digest": "c" * 64,
                "business_sender": "synthetic",
                "waba_id": "synthetic",
                "phone_id": "synthetic",
            }.items()
            if k
            in __import__(
                "apps.reservations.message_receipts", fromlist=["IDENTITY_FIELDS"]
            ).IDENTITY_FIELDS
        },
        source_binding={
            "morning_source_version": "unified-morning-2",
            "render_source_event_id": facts["render_source_event_id"],
            "resource_binding": facts["resource_binding"],
        },
        state=state,
        attempts_claimed=claims,
    )


@pytest.mark.parametrize("kind", ["payment_link", "payment_success"])
def test_financial_personal_changes_keep_resource_fingerprint_and_bound_content(source, kind):
    stay = source
    if kind == "payment_success":
        pay(stay)
    row = relay.WebsiteMessageRelay.objects.get(message_type=kind)
    before = snapshot(row)
    assert before["domain_authorized"] is True, before
    assert before["core_delivery_verified"] is False
    assert before["financial_conditions_verified"] is True
    old = bind(row, before)
    core_tests.update(
        stay, guest_name="Synthetic Later Personal", guest_email="later@example.invalid"
    )
    after = snapshot(row)
    assert after["job_sha256"] == before["job_sha256"]
    assert after["resource_binding"] == before["resource_binding"]
    assert after["variables"]["guest_name"] == before["variables"]["guest_name"]
    assert after["financial_identity"] == before["financial_identity"]
    assert after["reservation_revision"] == before["reservation_revision"]
    assert after["latest_data_revision"] != before["latest_data_revision"]
    assert after["source_snapshot"]["guest_name"] == stay.guest_name
    assert after["source_snapshot"]["source_event_id"] == after["latest_data_event_id"]
    assert after["source_snapshot"]["booking_verified"] is True
    assert after["source_snapshot"]["hostaway_reservation_id"]
    assert after["source_snapshot"]["payment_verified"] is (kind == "payment_success")
    assert after["source_snapshot"]["payment_status"] == (
        "paid" if kind == "payment_success" else "unpaid"
    )
    old.refresh_from_db()
    assert old.attempts_claimed == 0
    core_tests.previous.export("resource-personal-" + kind, {"before": before, "after": after})


@pytest.mark.parametrize("kind", ["payment_link", "payment_success"])
def test_new_phone_has_new_presentation_of_same_original_resource_and_keeps_unknown(source, kind):
    stay = source
    if kind == "payment_success":
        pay(stay)
    oldrow = relay.WebsiteMessageRelay.objects.get(message_type=kind)
    before = snapshot(oldrow)
    old = bind(oldrow, before, state="uncertain", claims=1)
    core_tests.update(stay, guest_phone="+16502530001")
    newrow = relay.WebsiteMessageRelay.objects.get(
        message_type=kind, recipient_epoch_id=stay.latest_communication_event().pk
    )
    after = snapshot(newrow)
    assert oldrow.event_id == newrow.event_id
    assert before["source_event_key"] == after["source_event_key"]
    assert (
        oldrow.job_sha256 != newrow.job_sha256 and before["semantic_key"] != after["semantic_key"]
    )
    assert relay.current_event(oldrow) is None
    old.refresh_from_db()
    assert old.state == "uncertain" and old.attempts_claimed == 1
    assert after["domain_authorized"] is True
    assert stay.attempts.count() == 0
    assert stay.payment_link_deliveries.count() == 1
    core_tests.previous.export("resource-phone-" + kind, {"old": before, "current": after})


@pytest.mark.parametrize("kind", ["payment_link", "payment_success"])
def test_financial_material_change_still_blocks_resource(source, kind):
    stay = source
    if kind == "payment_success":
        pay(stay)
    row = relay.WebsiteMessageRelay.objects.get(message_type=kind)
    type(stay).objects.filter(pk=stay.pk).update(amount_sar=stay.amount_sar + 1)
    result = (
        financial.payment_link_source(row.event_id, "07")
        if kind == "payment_link"
        else financial.payment_confirmation_source(row.event_id, "07")
    )
    assert result.get("available") is False


def test_snapshot_updates_payment_bookkeeping_without_creating_a_core_data_event(source):
    original = source.latest_communication_event()
    assert original.payload["payment_verified"] is False
    pay(source)
    row = relay.WebsiteMessageRelay.objects.get(message_type="payment_success")
    current = snapshot(row)
    assert current["latest_data_event_id"] == str(original.pk)
    assert current["source_snapshot"]["source_event_id"] == str(original.pk)
    assert current["source_snapshot"]["payment_verified"] is True
    assert current["source_snapshot"]["payment_status"] == "paid"
    original.refresh_from_db()
    assert original.payload["payment_verified"] is False  # Immutable historical bytes.


def test_checkout_resource_identity_and_original_due_survive_personal_and_phone_changes(source):
    stay = source
    original = relay.WebsiteMessageRelay.objects.get(message_type="reminder_checkout")
    before = snapshot(original)
    core_tests.update(stay, guest_name="Synthetic Personal")
    personal = snapshot(original)
    assert personal["job_sha256"] == before["job_sha256"]
    assert personal["source_snapshot"]["guest_name"] == stay.guest_name
    assert personal["source_snapshot"]["source_event_id"] == personal["latest_data_event_id"]
    core_tests.update(stay, guest_phone="+16502530001")
    current = relay.WebsiteMessageRelay.objects.get(
        message_type="reminder_checkout", recipient_epoch_id=stay.latest_communication_event().pk
    )
    assert original.event_id == current.event_id and original.job_sha256 != current.job_sha256
    assert original.not_before == current.not_before == stay.ends_at - timedelta(hours=1)
    assert relay.current_event(original) is None
    core_tests.previous.export(
        "resource-checkout", {"before": before, "personal": personal, "current": snapshot(current)}
    )


def test_old_null_uniqueness_and_new_epoch_uniqueness_both_hold(source):
    row = relay.WebsiteMessageRelay.objects.get(message_type="payment_link")
    kwargs = {
        k: getattr(row, k)
        for k in (
            "scenario",
            "financial",
            "event_id",
            "stay_id",
            "revision",
            "message_type",
            "job_sha256",
            "source_occurred_at",
            "not_before",
            "expires_at",
        )
    }
    relay.WebsiteMessageRelay.objects.create(**kwargs)
    with pytest.raises(IntegrityError), transaction.atomic():
        relay.WebsiteMessageRelay.objects.create(**kwargs)
    with pytest.raises(IntegrityError), transaction.atomic():
        relay.WebsiteMessageRelay.objects.create(
            **kwargs, recipient_epoch_id=row.recipient_epoch_id
        )
    assert (
        relay.WebsiteMessageRelay.objects.filter(
            event_id=row.event_id, message_type="payment_link"
        ).count()
        == 2
    )


@pytest.mark.parametrize("kind", ["payment_link", "payment_success"])
def test_financial_resource_independent_ack_rebuilds_template_before_any_attempt(
    source, monkeypatch, kind
):
    from apps.reservations import message_receipts as receipts

    if kind == "payment_success":
        pay(source)
    row = relay.WebsiteMessageRelay.objects.get(message_type=kind)
    event = source.latest_communication_event()
    row, facts, proof, wrapper = core_tests.prepare((source, event, {kind: row}), kind, monkeypatch)
    assert receipts.reconcile(row.pk, proof["request_id"], "synthetic-cap") == "prepared"
    stored = WebsiteMessageExpectation.objects.get()
    assert stored.source_binding["resource_binding"] == facts["resource_binding"]
    assert stored.attempts_claimed == 0 and source.attempts.count() == 0
    core_tests.previous.export(
        "resource-ACK-" + kind,
        {
            "source_facts": facts,
            "context": wrapper["context"],
            "proof": proof,
            "stored_source_binding": stored.source_binding,
        },
    )


@pytest.mark.parametrize("kind", ["payment_link", "payment_success"])
def test_financial_http_refresh_uses_existing_family_path_and_scope14(
    source, monkeypatch, client, kind
):
    import json

    from django.urls import reverse

    from tests.test_s07_attempt_http import post

    if kind == "payment_success":
        pay(source)
    row = relay.WebsiteMessageRelay.objects.get(message_type=kind)
    row, facts, proof, wrapper = core_tests.prepare(
        (source, source.latest_communication_event(), {kind: row}), kind, monkeypatch
    )
    reply = post(client, proof, first=True)
    assert reply.status_code == 200, reply.content
    auth = reply.json()["read_authorization"]
    path = (
        "integrations:morning07_payment_link_source_authorization"
        if kind == "payment_link"
        else "integrations:morning07_payment_source_authorization"
    )
    response = client.post(
        reverse(path),
        data=json.dumps({"job_sha256": row.job_sha256}),
        content_type="application/json",
        **{"HTTP_" + auth["header"].upper().replace("-", "_"): auth["capability"]},
    )
    assert response.status_code == 200, response.content
    assert len(response.json()["attempt_read_scope"]) == 14
    core_tests.previous.export(
        "http-scope-" + kind,
        {
            "source_response": response.json(),
            "authorization_metadata": {k: v for k, v in auth.items() if k != "capability"},
        },
    )
