"""Owner measurement authority never creates a payment or rewrites old events."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from django.utils import timezone

from apps.core.direct_ads_business_facts import (
    OWNER_VERSION,
    sign_facts,
    signing_key,
    validate_facts,
)
from apps.core.models import MarketingEventReceipt
from apps.core.site_business_facts import build_site_facts
from apps.reservations.models import RefundObligation, Reservation
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_business_events import ReceiverClient, ack_for, enabled, op_for
from tests.test_site_paid_purchase import source_settings  # noqa: F401
from tests.test_site_paid_purchase import stay as _stay
from tests.test_stay_extensions import setup_extension  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]


def stay(**kwargs):
    local, request, attempt = _stay(**kwargs)
    local.property.hostaway_listing_map_id = local.hostaway_listing_map_id
    local.property.save()
    return local, request, attempt


def owner_facts(local, settings):
    settings.ADS_SITE_OWNER_ACCEPTANCE_ENABLED = True
    return build_site_facts(local)


@pytest.mark.parametrize("status", ["failed", "pending", "unknown", "review"])
def test_absence_of_independent_proof_is_not_a_business_debt_or_synthetic_payment(settings, status):
    local, _, attempt = stay()
    attempt.status, attempt.verified_at = status, None
    attempt.save()
    legacy = build_site_facts(local)
    facts = owner_facts(local, settings)
    assert facts["financial"] == legacy["financial"]
    assert facts["financial"]["state"] != "verified"
    assert facts["owner_attestation"]["blockers"] == []
    assert facts["owner_attestation"]["payment_record"] is None
    assert facts["order_id"] == legacy["order_id"]
    assert facts["contract_version"] == OWNER_VERSION
    assert not MarketingEventReceipt.objects.exists()
    attempt.refresh_from_db()
    assert attempt.status == status and attempt.verified_at is None


def test_partial_actual_capture_supplies_original_record_time_without_claiming_full_payment(
    settings,
):
    local, request, attempt = stay()
    request.amount_sar = attempt.amount = Decimal("1")
    request.save()
    attempt.save()
    legacy = build_site_facts(local)
    facts = owner_facts(local, settings)
    assert facts["financial"] == legacy["financial"]
    assert facts["financial"]["state"] == "unknown"
    assert facts["financial"]["paid_total"] is None
    a = facts["owner_attestation"]
    assert a["blockers"] == []
    assert a["payment_record"] == {
        "at": attempt.verified_at.isoformat(),
        "basis": "site_verified",
        "evidence_ref": facts["financial"]["evidence_ref"],
    }


def test_partial_receipt_supplies_actual_time_without_rewriting_receipt_or_full_paid_totals(
    settings,
):
    local, _, _ = stay(offline=True)
    receipt = local.offline_payment_receipt
    receipt.amount = Decimal("1")
    receipt.save()
    facts = owner_facts(local, settings)
    assert facts["financial"]["state"] == "unresolved"
    assert facts["financial"]["paid_total"] is None
    assert facts["owner_attestation"]["payment_record"]["at"] == receipt.received_at.isoformat()
    assert facts["owner_attestation"]["blockers"] == []
    receipt.refresh_from_db()
    assert receipt.amount == Decimal("1")


def test_actual_native_creation_survives_approved_stay_and_guest_changes(settings):
    local, _, _ = stay()
    original = local.created_at
    local.check_in += timedelta(days=1)
    local.check_out += timedelta(days=2)
    local.guests += 1
    local.save()
    a = owner_facts(local, settings)["owner_attestation"]
    assert a["booking_created_at"] == original.isoformat()
    assert a["booking_created_basis"] == "site_reservation_created_at"
    assert a["checkin_at"] == local.check_in.isoformat() + "T00:00:00+03:00"
    assert a["checkin_precision"] == "date" and a["checkin_timezone"] == "Asia/Riyadh"


def test_non_native_or_inconsistent_source_creation_is_not_private_register_time(settings):
    local, _, _ = stay()
    local.booking_intent = None
    local.save()
    a = owner_facts(local, settings)["owner_attestation"]
    assert a["booking_created_at"] is None and a["booking_created_basis"] == "unknown"


def test_original_pre2026_creation_is_not_replaced_with_now_and_future_proxy_is_not_paid_at(
    settings,
):
    local, _, attempt = stay()
    old = timezone.datetime(2025, 12, 1, tzinfo=timezone.get_default_timezone())
    type(local.booking_intent).objects.filter(pk=local.booking_intent_id).update(
        created_at=old - timedelta(seconds=1)
    )
    Reservation.objects.filter(pk=local.pk).update(created_at=old)
    local.refresh_from_db()
    attempt.status, attempt.verified_at = "failed", None
    attempt.save()
    local.check_in = timezone.localdate() + timedelta(days=10)
    local.check_out = local.check_in + timedelta(days=1)
    facts = owner_facts(local, settings)
    assert datetime.fromisoformat(facts["owner_attestation"]["booking_created_at"]) == old
    assert facts["financial"]["paid_at"] is None
    assert facts["owner_attestation"]["checkin_at"].startswith(local.check_in.isoformat())


@pytest.mark.parametrize(
    "change,reason",
    [
        ("cancel", "booking_cancelled"),
        ("creating", "booking_not_created"),
        ("refund", "refund_or_reversal"),
        ("obligation", "refund_obligation"),
        ("currency", "currency_conflict"),
        ("invalid_booking_value", "value_conflict"),
        ("binding", "payment_evidence_conflict"),
    ],
)
def test_real_negative_evidence_is_explicit_and_cannot_be_removed_by_owner_policy(
    settings, change, reason
):
    local, request, attempt = stay()
    if change == "cancel":
        local.normalized_status = "cancelled"
    elif change == "creating":
        local.normalized_status = "creating"
    elif change == "refund":
        attempt.status = "partially_refunded"
    elif change == "obligation":
        RefundObligation.objects.create(
            reservation=local, reason="cancellation", amount=1, currency="SAR"
        )
    elif change == "currency":
        local.currency = "USD"
    elif change == "invalid_booking_value":
        local.total_price = Decimal(0)
    else:
        request.environment = "test"
    local.save()
    attempt.save()
    request.save()
    assert reason in owner_facts(local, settings)["owner_attestation"]["blockers"]


def test_overcollection_alone_does_not_block_booking_value_or_invent_a_refund(settings):
    local, request, attempt = stay()
    booking_value = local.total_price
    request.amount_sar = attempt.amount = booking_value + Decimal(1)
    request.save()
    attempt.save()
    legacy = build_site_facts(local)
    facts = owner_facts(local, settings)
    assert facts["financial"] == legacy["financial"]
    assert facts["financial"]["state"] == "unresolved"
    assert facts["financial"]["refunded_total"] is None
    assert facts["owner_attestation"]["blockers"] == []
    assert Decimal(facts["financial"]["booking_total"]) == booking_value
    assert not local.refund_obligations.exists()
    assert facts["owner_attestation"]["payment_record"]["at"] == attempt.verified_at.isoformat()


def test_null_ha_retains_same_identity_and_private_payment_record_without_financial_claim(settings):
    local, _, _ = stay(offline=True)
    before = build_site_facts(local)
    local.hostaway_reservation_id = None
    local.normalized_status = "awaiting_payment"
    local.save()
    facts = owner_facts(local, settings)
    assert facts["hostaway_id"] is None and facts["contract_version"] == OWNER_VERSION
    assert facts["financial"]["paid_at"] is None and facts["financial"]["paid_total"] is None
    assert facts["owner_attestation"]["payment_record"]["basis"] == "site_offline_received"
    assert "booking_not_created" in facts["owner_attestation"]["blockers"]
    assert facts["order_id"] == before["order_id"] and facts["site_alias"] == before["site_alias"]


def test_independent_child_does_not_require_automation_ack_payment_or_old_draft_amount(
    settings, request
):
    case = request.getfixturevalue("setup_extension")
    case.property.hostaway_listing_id = 8002
    case.property.slug = "synthetic-extension-base"
    case.property.save()
    local, _, attempt = stay()
    local.property.hostaway_listing_map_id = None
    local.property.save()
    case.property.hostaway_listing_map_id = local.hostaway_listing_map_id
    case.property.save()
    local.property = case.property
    local.save()
    extension = case.extension
    extension.reservation, extension.state = local, "created_unpaid"
    extension.ownership_acknowledged = False
    extension.save()
    attempt.status, attempt.verified_at = "failed", None
    attempt.save()
    facts = owner_facts(local, settings)
    assert facts["extension"]["kind"] == "independent_child"
    assert facts["financial"]["state"] != "verified"
    assert facts["owner_attestation"]["blockers"] == []
    assert Decimal(facts["financial"]["booking_total"]) == local.total_price
    assert facts["extension"]["parent_hostaway_id"] != facts["hostaway_id"]


@pytest.mark.parametrize(
    "change",
    [
        "unknown_field",
        "extra_record",
        "future_record",
        "wrong_boundary",
        "unknown_blocker",
        "naive_creation",
    ],
)
def test_versioned_signed_profile_rejects_unreviewed_fields_and_fabricated_time(settings, change):
    local, _, _ = stay()
    facts = owner_facts(local, settings)
    a = facts["owner_attestation"]
    if change == "unknown_field":
        a["guest_email"] = "synthetic@example.invalid"
    elif change == "extra_record":
        a["payment_record"]["paid_total"] = "1"
    elif change == "future_record":
        a["payment_record"]["at"] = (timezone.now() + timedelta(days=2)).isoformat()
    elif change == "wrong_boundary":
        a["checkin_at"] = local.check_in.isoformat() + "T15:00:00+03:00"
    elif change == "unknown_blocker":
        a["blockers"] = ["missing_independent_receipt"]
    else:
        a["booking_created_at"] = "2026-01-01T00:00:00"
    with pytest.raises(ValueError):
        sign_facts(facts, signing_key("synthetic-only"))


def test_old_pending_envelope_replays_byte_for_byte_after_enabling_owner_profile(settings):
    from apps.core import site_business_events as events

    local, _, _ = stay()
    enabled(settings)
    op = op_for(local)
    bodies = []

    def receiver(request):
        bodies.append(request.content)
        if len(bodies) == 1:
            raise httpx.ReadTimeout("lost original ACK")
        return httpx.Response(200, json=ack_for(json.loads(request.content), "duplicate"))

    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:
        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
        settings.ADS_SITE_OWNER_ACCEPTANCE_ENABLED = True
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
    assert len(bodies) == 2 and bodies[0] == bodies[1]
    old = json.loads(bodies[0])["payload"]
    assert old["contract_version"] != OWNER_VERSION and "owner_attestation" not in old
    # The next business event uses the additive profile, with the same order.
    events.mark_site_events([local.pk])
    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
    new = json.loads(bodies[-1])["payload"]
    assert new["contract_version"] == OWNER_VERSION
    assert new["order_id"] == old["order_id"] and new["revision"] > old["revision"]
    assert validate_facts(deepcopy(new)) == new
