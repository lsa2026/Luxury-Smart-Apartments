"""Site facts without channel payment reads or any outbound calls."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.core.attribution_models import BookingAttribution
from apps.core.direct_ads_business_facts import sign_facts, signing_key
from apps.core.models import MarketingEventReceipt
from apps.core.site_business_facts import build_site_facts
from apps.reservations.models import RefundObligation
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import source_settings, stay  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]


@pytest.mark.parametrize("offline", [False, True])
def test_verified_site_alone_is_signed_without_channel_mirror_or_read(settings, offline):
    local, _, attempt = stay(offline=offline)
    payload = build_site_facts(local)
    f = payload["financial"]
    assert f["state"] == "verified" and Decimal(f["paid_total"]) == local.total_price
    assert f["basis"] == ("site_offline_received" if offline else "site_verified")
    assert f["paid_at"] == (
        local.offline_payment_receipt.received_at.isoformat()
        if offline
        else attempt.verified_at.isoformat()
    )
    assert f["refunded_total"] == "0"
    assert sign_facts(payload, signing_key(settings.SECRET_KEY))["payload"] == payload
    assert not MarketingEventReceipt.objects.exists()


@pytest.mark.parametrize("change", ["absent_site_time", "failed_site"])
def test_absent_complete_site_proof_allows_independent_channel_evidence_without_inventing_it(
    change,
):
    local, _, attempt = stay()
    attempt.verified_at = None
    if change == "failed_site":
        attempt.status = "failed"
    attempt.save()
    f = build_site_facts(local)["financial"]
    assert f["state"] == "unknown"
    assert all(f[k] is None for k in ("paid_total", "paid_at", "refunded_total"))
    assert f["basis"] == "unknown"  # Receiver must prove actual HA payment itself.


@pytest.mark.parametrize(
    "status", ["pending", "unknown", "review", "refunded", "partially_refunded"]
)
def test_known_payment_problem_never_becomes_absence_or_paid(status):
    local, _, attempt = stay()
    attempt.status = status
    attempt.save()
    assert build_site_facts(local)["financial"]["state"] == (
        "refunded" if "refunded" in status else "unresolved"
    )


@pytest.mark.parametrize("change", ["pid", "currency", "amount", "test_environment", "future_time"])
def test_invalid_complete_site_capture_is_held(change, settings):
    local, request, attempt = stay()
    if change == "pid":
        attempt.provider_payment_id = None
    elif change == "currency":
        local.currency = "USD"
        local.save()
    elif change == "amount":
        attempt.amount -= Decimal(1)
    elif change == "test_environment":
        request.environment = "test"
        request.save()
    else:
        attempt.verified_at = timezone.now() + timedelta(days=1)
    attempt.save()
    assert build_site_facts(local)["financial"]["state"] == "unresolved"


def test_refund_obligation_is_not_zero_refund_or_channel_fallback():
    local, _, _ = stay(offline=True)
    RefundObligation.objects.create(
        reservation=local, reason="cancellation", amount=10, currency="SAR"
    )
    facts = build_site_facts(local)
    assert facts["financial"]["state"] == "unresolved"
    assert facts["financial"]["refunded_total"] is None


def test_partial_site_record_without_uncertain_attempt_is_absence_of_full_proof_not_paid():
    local, request, attempt = stay()
    request.amount_sar = Decimal("500")
    request.save()
    attempt.amount = request.amount_sar
    attempt.save()
    facts = build_site_facts(local)
    assert facts["financial"]["state"] == "unknown"
    assert facts["financial"]["paid_total"] is None


def test_cancel_denial_and_test_are_current_restrictions_without_rekey():
    local, _, _ = stay()
    original = build_site_facts(local)
    BookingAttribution.objects.create(
        quote=local.booking_intent.quote,
        linkage="none",
        closure_method="website",
        revoked_at=timezone.now(),
    )
    local.is_test = True
    local.normalized_status = "cancelled"
    local.save()
    facts = build_site_facts(local)
    assert facts["is_test"] and facts["denied"]
    assert facts["financial"]["state"] == "unresolved"
    assert (
        facts["order_id"] == original["order_id"] and facts["site_alias"] == original["site_alias"]
    )


def test_preha_is_nonfinancial_then_links_same_identity_with_original_payment_time(settings):
    from django.db import transaction

    from apps.core.hostaway_purchase_identity import metadata_operation_locked

    local, _, _ = stay(offline=True)
    real_id = local.hostaway_reservation_id
    local.hostaway_reservation_id = None
    local.normalized_status = "awaiting_payment"
    local.save()
    with transaction.atomic():
        metadata_operation_locked(local)
    before = build_site_facts(local, revision=2)
    assert before["contract_version"] == "site01-hostaway-business-facts-2"
    assert before["hostaway_id"] is None and before["financial"]["state"] != "verified"
    assert all(before["financial"][k] is None for k in ("paid_total", "refunded_total", "paid_at"))
    sign_facts(before, signing_key(settings.SECRET_KEY))
    local.hostaway_reservation_id = real_id
    local.normalized_status = "confirmed"
    local.save()
    after = build_site_facts(local, revision=3)
    assert after["contract_version"] == "site01-hostaway-business-facts-1"
    assert after["financial"]["state"] == "verified"
    assert before["site_alias"] == after["site_alias"] and before["order_id"] == after["order_id"]
    assert after["financial"]["paid_at"] == local.offline_payment_receipt.received_at.isoformat()


def test_verified_modification_without_original_purchase_time_is_absence_not_conflict():
    from apps.reservations.models import BookingModificationRequest

    local, request, attempt = stay()
    change = BookingModificationRequest.objects.create(
        reservation=local,
        status="completed",
        request_type="change_guests",
        old_check_in=local.check_in,
        old_check_out=local.check_out,
        old_guests=1,
        old_total=local.total_price,
        currency=local.currency,
        expires_at=timezone.now() + timedelta(days=1),
        idempotency_key="a" * 64,
        session_key_hash="b" * 64,
    )
    attempt.modification_request = change
    attempt.save()
    f = build_site_facts(local)["financial"]
    assert f["state"] == "unknown"
    assert f["paid_at"] is None and f["paid_total"] is None
    assert f["basis"] == "unknown"
