"""Real domain/DB, fake provider only; never sends to a guest or Google."""

import json
from copy import deepcopy
from unittest.mock import Mock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from django.db import DatabaseError, transaction

from apps.core.direct_ads_business_facts import sign_facts, signing_key, verify_facts
from apps.core.hostaway_business_metadata import _facts, deliver_business_metadata
from apps.core.hostaway_purchase_identity import metadata_operation_locked, original_pin, stored_pin
from apps.core.models import MarketingEventReceipt
from apps.core.paid_feed_models import PaidPurchaseIdentity
from apps.reservations.models import HostawayReservationOperation
from tests.test_direct_ads_business_facts import example
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import document, source_settings, stay  # noqa: F401
from tests.test_website_paid_purchase import charges_for

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]


class Provider:
    def __init__(self, doc):
        self.document = deepcopy(doc)
        self.document["result"]["customFieldValues"] = []
        self.puts = []
        self.timeout = False
        self.commit = True
        self.normalize_status = False
        self.public = False

    def _get_json(self, path, *, params):
        if path == "/reservations/customFields":
            return {
                "result": [
                    {
                        "id": 108391,
                        "name": "lsa_ads_business_facts_v1",
                        "type": "textarea",
                        "objectType": "reservation",
                        "isPublic": self.public,
                    }
                ]
            }
        return deepcopy(self.document)

    def _put_json(self, path, *, json_body):
        assert set(json_body) == {"customFieldValues"}
        assert len(json_body["customFieldValues"]) == 1
        assert json_body["customFieldValues"][0]["customFieldId"] == 108391
        self.puts.append(deepcopy(json_body))
        if self.commit:
            self.document["result"]["customFieldValues"] = [
                item
                for item in self.document["result"]["customFieldValues"]
                if item["customFieldId"] != 108391
            ] + deepcopy(json_body["customFieldValues"])
            if self.normalize_status:
                self.document["result"]["status"] = "modified"
        if self.timeout:
            raise TimeoutError("synthetic")
        return {"status": "success"}


def operation(local):
    with transaction.atomic():
        return metadata_operation_locked(local)


def enable(settings):
    settings.HOSTAWAY_BUSINESS_METADATA_ENABLED = True
    settings.HOSTAWAY_BUSINESS_METADATA_MERGE_VERIFIED = True
    settings.HOSTAWAY_BUSINESS_METADATA_FIELD_ID = 108391


def synthetic_facts(local, pin):
    facts = example()
    facts.update(
        hostaway_id=str(local.hostaway_reservation_id),
        site_alias=pin["site_alias"],
        order_id=pin["order_id"],
    )
    return facts


def test_disabled_and_unverified_provider_gate_are_zero_query(settings, django_assert_num_queries):
    with django_assert_num_queries(0):
        assert deliver_business_metadata("not-an-id") == {"status": "disabled"}
        settings.HOSTAWAY_BUSINESS_METADATA_ENABLED = True
        assert deliver_business_metadata("not-an-id") == {"status": "not_ready"}


def test_pin_immutable_in_database_but_revision_denial_test_facts_remain_mutable():
    local, _, _ = stay()
    op = operation(local)
    pin = stored_pin(local)
    ctx = {**op.ads_context, "hint_generation": 2, "current_test": True, "denied": True}
    HostawayReservationOperation.objects.filter(pk=op.pk).update(ads_context=ctx)
    with pytest.raises(DatabaseError), transaction.atomic():
        HostawayReservationOperation.objects.filter(pk=op.pk).update(
            ads_context={"identity": {**pin, "order_id": "e" * 40}}
        )
    assert stored_pin(local) == pin
    assert not MarketingEventReceipt.objects.exists() and not PaidPurchaseIdentity.objects.exists()


def test_legacy_unknown_create_cannot_be_adopted_by_metadata():
    local, _, _ = stay()
    HostawayReservationOperation.objects.create(
        reservation=local,
        operation_type="create_reservation",
        status="unknown",
        attempt_count=1,
        idempotency_key="synthetic-unknown",
        request_fingerprint="a" * 64,
    )
    with pytest.raises(ValueError, match="creation_unresolved"):
        operation(local)


@pytest.mark.parametrize("timeout,commit", [(False, True), (True, True), (True, False)])
def test_one_owned_value_only_timeout_is_readback_only_and_echo_does_not_loop(
    settings, timeout, commit
):
    local, _, _ = stay()
    op = operation(local)
    provider = Provider(document(local))
    provider.timeout, provider.commit = timeout, commit
    facts = synthetic_facts(local, stored_pin(local))
    enable(settings)
    with patch("apps.core.hostaway_business_metadata._facts", return_value=facts):
        first = deliver_business_metadata(op.pk, client=provider)
        second = deliver_business_metadata(op.pk, client=provider)
        third = deliver_business_metadata(op.pk, client=provider)
    assert len(provider.puts) == 1
    if commit:
        assert second["status"] == third["status"] == "succeeded"
        op.refresh_from_db()
        assert op.ads_context["pending"] is None
    else:
        assert first["status"] == second["status"] == third["status"] == "unknown"
    assert not MarketingEventReceipt.objects.exists()


def test_real_vendor_observed_status_transition_is_detected_without_automatic_compensation(
    settings,
):
    local, _, _ = stay()
    op = operation(local)
    provider = Provider(document(local))
    provider.normalize_status = True
    facts = synthetic_facts(local, stored_pin(local))
    enable(settings)
    with patch("apps.core.hostaway_business_metadata._facts", return_value=facts):
        first = deliver_business_metadata(op.pk, client=provider)
        second = deliver_business_metadata(op.pk, client=provider)
    assert first["status"] == "unknown" and second["status"] == "blocked"
    assert second["code"] == "business_metadata_non_owned_changed"
    assert len(provider.puts) == 1 and provider.document["result"]["status"] == "modified"


def test_public_field_never_receives_any_metadata(settings):
    local, _, _ = stay()
    op = operation(local)
    provider = Provider(document(local))
    provider.public = True
    enable(settings)
    assert deliver_business_metadata(op.pk, client=provider)["status"] == "blocked"
    assert not provider.puts


def test_foreign_fields_block_before_put_until_nonempty_merge_is_proven(settings):
    local, _, _ = stay()
    op = operation(local)
    provider = Provider(document(local))
    provider.document["result"]["customFieldValues"] = [{"customFieldId": 77, "value": "unchanged"}]
    enable(settings)
    with patch(
        "apps.core.hostaway_business_metadata._facts",
        return_value=synthetic_facts(local, stored_pin(local)),
    ):
        result = deliver_business_metadata(op.pk, client=provider)
    assert result == {"status": "blocked", "code": "business_metadata_foreign_fields_unverified"}
    assert not provider.puts


def test_pinned_identity_is_shared_by_site_projection_and_browser_receipt_without_new_order():
    from apps.core.hostaway_purchase_identity import pinned_order
    from apps.core.site_paid_purchase import _order_for
    from apps.payments.purchase_receipts import receipt_for

    local, _, attempt = stay()
    operation(local)
    pinned = pinned_order(local)
    assert _order_for(local, attempt) == pinned
    receipt = receipt_for(attempt)
    assert receipt.object_reference_hash == pinned and receipt_for(attempt).pk == receipt.pk
    assert MarketingEventReceipt.objects.count() == 1 and not PaidPurchaseIdentity.objects.exists()


def test_business_commit_queues_metadata_when_ads_collector_is_retired(
    settings,
    django_capture_on_commit_callbacks,
):
    from apps.core.paid_feed_models import PaidPurchaseControl

    local, _, _ = stay()
    enable(settings)
    settings.ADS_BOOKING_REGISTER_ENABLED = False
    with patch("apps.reservations.tasks.publish_hostaway_business_metadata.delay") as task:
        with django_capture_on_commit_callbacks(execute=True):
            local.is_test = True
            local.save(update_fields=["is_test"])
    assert task.call_count == 1
    assert local.hostaway_operations.filter(operation_type="business_metadata").count() == 1
    assert not PaidPurchaseControl.objects.exists()


def test_old_prepared_zero_attempt_create_is_not_silently_pinned(settings):
    from apps.core.hostaway_purchase_identity import pin_creation_locked

    local, _, _ = stay()
    local.hostaway_reservation_id = None
    local.normalized_status = "pending"
    local.save()
    op = HostawayReservationOperation.objects.create(
        reservation=local,
        operation_type="create_reservation",
        idempotency_key="old-zero-attempt",
        request_fingerprint="a" * 64,
    )
    settings.ADS_HOSTAWAY_IDENTITY_ENABLED = True
    assert pin_creation_locked(op, local, created=False) is None
    assert not stored_pin(local)


def test_new_business_hint_arriving_during_provider_write_is_not_lost(settings):
    local, _, _ = stay()
    op = operation(local)
    provider = Provider(document(local))
    actual_put = provider._put_json

    def changed(path, *, json_body):
        live = HostawayReservationOperation.objects.get(pk=op.pk)
        live.ads_context["hint_generation"] = 1
        live.save(update_fields=["ads_context"])
        return actual_put(path, json_body=json_body)

    provider._put_json = changed
    enable(settings)
    with patch(
        "apps.core.hostaway_business_metadata._facts",
        return_value=synthetic_facts(local, stored_pin(local)),
    ):
        assert deliver_business_metadata(op.pk, client=provider)["status"] == "pending"
        assert deliver_business_metadata(op.pk, client=provider)["status"] == "succeeded"
    assert len(provider.puts) == 1


@pytest.mark.parametrize("lost_response", [False, True])
def test_first_create_carries_same_pin_and_unknown_post_is_never_replayed(settings, lost_response):
    from apps.core.direct_ads_identity_contract import parse_marker
    from apps.integrations.hostaway.exceptions import HostawayTimeoutError
    from apps.reservations.services.hostaway_booking import (
        HostawayBookingService,
        prepare_local_reservation,
    )
    from tests.test_hostaway_booking_phase5 import (
        AvailabilityStub,
        complete_availability,
        create_result,
        make_intent,
        successful_payment,
    )

    intent = make_intent(listing_map_id=315814)
    local = prepare_local_reservation(intent)
    successful_payment(intent)
    provider = Mock()
    provider.create_reservation_with_price_details.side_effect = (
        HostawayTimeoutError("synthetic") if lost_response else [create_result(local)]
    )
    settings.ADS_HOSTAWAY_IDENTITY_ENABLED = True
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    settings.HOSTAWAY_DIRECT_CHANNEL_ID = 2000
    service = HostawayBookingService(
        client=provider,
        availability_service=AvailabilityStub(complete_availability(intent)),
    )
    first = service.create_hostaway_reservation(local)
    assert first.code in {"confirmed", "hostaway_create_uncertain"}, first.code
    second = service.create_hostaway_reservation(first.reservation)
    assert provider.create_reservation_with_price_details.call_count == 1
    request = provider.create_reservation_with_price_details.call_args.args[0]
    assert parse_marker(request.host_note) == stored_pin(local)
    assert second.code == ("hostaway_create_uncertain" if lost_response else "already_confirmed")
    assert not MarketingEventReceipt.objects.exists()


@pytest.mark.parametrize(
    "basis", ["site", "offline", "hostaway_no_site_time", "hostaway_failed_site"]
)
def test_actual_source_financial_evidence_and_hostaway_utc_are_signed_distinctly(settings, basis):
    local, _, attempt = stay(offline=basis == "offline")
    rows = []
    if basis.startswith("hostaway"):
        attempt.verified_at = None
        if basis == "hostaway_failed_site":
            attempt.status = "failed"
        attempt.save()
        rows = charges_for(local)
    with patch("apps.core.hostaway_business_metadata.read_booking_charges", return_value=rows):
        facts = _facts(local, document(local), Mock(), original_pin(local))
    assert facts["financial"]["state"] == "verified"
    assert facts["financial"]["basis"] == (
        "site_offline_received"
        if basis == "offline"
        else "hostaway_paid_registration_utc"
        if basis.startswith("hostaway")
        else "site_verified"
    )
    key = signing_key(settings.SECRET_KEY)
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    assert verify_facts(sign_facts(facts, key), public) == facts
    assert not MarketingEventReceipt.objects.exists()


@pytest.mark.parametrize(
    "state", ["pending", "unknown", "review", "refunded", "partially_refunded"]
)
def test_unresolved_site_payment_never_becomes_unknown_for_hostaway_fallback(state):
    local, _, attempt = stay()
    attempt.status = state
    attempt.save()
    with patch(
        "apps.core.hostaway_business_metadata.read_booking_charges", return_value=charges_for(local)
    ):
        facts = _facts(local, document(local), Mock(), original_pin(local))
    assert facts["financial"]["state"] == "unresolved"


def test_same_order_value_change_keeps_original_paid_time_and_advances_revision(settings):
    local, _, _ = stay()
    op = operation(local)
    provider = Provider(document(local))
    facts = synthetic_facts(local, stored_pin(local))
    enable(settings)
    with patch("apps.core.hostaway_business_metadata._facts", return_value=facts):
        assert deliver_business_metadata(op.pk, client=provider)["status"] == "succeeded"
        facts["financial"].update(
            booking_total="1200", paid_total="1200", paid_at="2026-12-01T10:00:30Z"
        )
        assert deliver_business_metadata(op.pk, client=provider)["status"] == "succeeded"
    first, second = [
        json.loads(p["customFieldValues"][0]["value"])["payload"] for p in provider.puts
    ]
    assert first["order_id"] == second["order_id"]
    assert second["financial"]["paid_at"] == first["financial"]["paid_at"]
    assert second["financial"]["paid_total"] == "1200" and second["revision"] == 2
