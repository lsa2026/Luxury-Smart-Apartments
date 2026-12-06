"""Bounded history, durable outbox and owner-only source contracts on native DB."""

import hashlib
import json
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.db import transaction
from django.utils import timezone

from apps.core.booking_register_payload import (
    MEASUREMENT_AUTHORITY,
    build_record,
    canonical_json,
    make_batch,
    site_alias,
)
from apps.core.booking_register_signals import mark_dirty
from apps.core.booking_register_sync import HOSTAWAY_PAGINATION, sync_booking_register
from apps.core.booking_register_transport import RegisterTransportError, send_batch, validate_ack
from apps.core.paid_feed_models import (
    CONTROL_KEY,
    PaidPurchaseCandidate,
    PaidPurchaseControl,
    PaidPurchaseIdentity,
)
from apps.reservations.models import Reservation
from tests.test_hostaway_paid_source import charge, raw
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import source_settings, stay  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]
REVISION = "e" * 40
FIXTURES = Path(__file__).parent / "fixtures" / "booking-register"


def ack(payload, *, replay=False):
    return {
        "version": 1,
        "status": "committed",
        "batch_id": payload["batch_id"],
        "idempotency_key": payload["idempotency_key"],
        "source_digest": payload["source_digest"],
        "processed_count": len(payload["records"]),
        "checkpoint_at": payload["checkpoint_at"],
        "replayed": replay,
        "canonical_mappings": [
            {
                "proposed_source_record_id": r["booking"]["source_record_id"],
                "canonical_source_record_id": r["booking"]["source_record_id"],
            }
            for r in payload["records"]
        ],
    }


class EmptyHostaway:
    def _get_json(self, endpoint, params):
        assert endpoint == "/reservations"
        return {"status": "success", "count": 0, "result": []}


@pytest.fixture
def enabled(settings):
    settings.ADS_BOOKING_REGISTER_ENABLED = True
    settings.ADS_BOOKING_REGISTER_PASSWORD = "synthetic-only"
    settings.ADS_PAID_SOURCE_SYNC_ENABLED = False
    settings.ADS_PAID_SOURCE_EXPORT_ENABLED = False


def local_only():
    local, _, _ = stay()
    local.hostaway_reservation_id = None
    local.normalized_status = "create_pending"
    local.save()
    return local


def test_published_contract_vector_and_actual_payload_are_exact():
    contract = json.loads((FIXTURES / "contract.json").read_text())
    vector = json.loads((FIXTURES / "digest-vector.json").read_text())
    assert canonical_json(vector["unsigned_envelope"]) == vector["canonical_utf8"]
    assert (
        hashlib.sha256(canonical_json(vector["unsigned_envelope"]).encode()).hexdigest()
        == vector["sha256"]
    )
    record = build_record(document=raw(), charges=[charge()], revision=REVISION)
    payload = make_batch([record], REVISION)
    assert set(record["booking"]) == set(contract["record_shape"]["booking_required_keys"])
    assert set(payload) == set(contract["envelope_required_keys"])
    assert len(payload["idempotency_key"]) == 64 and int(payload["idempotency_key"], 16)
    assert set(ack(payload)) == set(contract["ack_required_keys"])
    assert record["booking"]["order_id"] is None  # No unpublished feed ownership.
    assert not PaidPurchaseIdentity.objects.exists()
    assert "synthetic+inquiry@gmail.com" not in canonical_json(payload)
    assert "+16502530000" not in canonical_json(payload)


def test_pending_site_booking_can_be_recorded_before_hostaway_and_is_never_a_purchase(enabled):
    local = local_only()
    result = build_record(local=local, revision=REVISION)
    assert result["booking"]["source_record_id"] == site_alias(local.pk)
    assert result["booking"]["eligibility_status"] == "record_only"
    assert result["booking"]["record_state"] == "withheld"
    assert not result["booking"]["financial_verified"]
    assert result["booking"]["order_id"] is None
    assert len(result["aliases"]) == 1 and result["aliases"][0]["system"] == "site01"


@pytest.mark.parametrize(
    "stamp", ["2026-12-01T10:00:00.12345+00:00", "2026-12-01T10:00:00.123450Z"]
)
def test_ack_compares_instants_not_postgres_timestamp_format(stamp):
    payload = make_batch(
        [build_record(document=raw(), charges=[charge()], revision=REVISION)], REVISION
    )
    payload["checkpoint_at"] = "2026-12-01T10:00:00.123450+00:00"
    reply = ack(payload)
    reply["checkpoint_at"] = stamp
    validate_ack(reply, payload)
    reply["checkpoint_at"] = "2026-12-01T10:00:00.123450"
    with pytest.raises(RegisterTransportError):
        validate_ack(reply, payload)


def test_more_than_500_old_site_bookings_are_resumed_without_snapshot_cutoff(enabled):
    local = local_only()
    values = {
        field.attname: getattr(local, field.attname)
        for field in local._meta.concrete_fields
        if not field.primary_key
        and field.name not in {"public_reference", "booking_intent", "created_at", "updated_at"}
    }
    Reservation.objects.bulk_create([Reservation(**values) for _ in range(501)])
    written = []

    def writer(payload):
        written.extend(payload["records"])
        return ack(payload)

    result = sync_booking_register(
        client=EmptyHostaway(), writer=writer, revision=REVISION, max_batches=40
    )
    assert result["status"] == "complete"
    assert len(written) == len({r["booking"]["source_record_id"] for r in written}) == 502
    state = PaidPurchaseControl.objects.get(pk=CONTROL_KEY).register_state
    assert state["history"]["complete"] and "outbox" not in state
    assert not PaidPurchaseCandidate.objects.exists()  # No parallel Site archive.


def test_unknown_commit_replays_exact_outbox_before_advancing_cursor(enabled):
    local_only()
    sent = []

    def uncertain(payload):
        sent.append(deepcopy(payload))
        raise RegisterTransportError("register_writer_unavailable")

    first = sync_booking_register(
        client=EmptyHostaway(), writer=uncertain, revision=REVISION, max_batches=1
    )
    assert first["status"] == "deferred"
    state = PaidPurchaseControl.objects.get(pk=CONTROL_KEY).register_state
    assert "site_after" not in state.get("history", {}) and state["outbox"]["payload"] == sent[0]
    later = timezone.now() + timedelta(minutes=2)

    def recovered(payload):
        assert payload == sent[0]
        return ack(payload, replay=True)

    with patch("apps.core.booking_register_sync.timezone.now", return_value=later):
        second = sync_booking_register(
            client=EmptyHostaway(), writer=recovered, revision="f" * 40, max_batches=1
        )
    assert second["registered"] == 1
    state = PaidPurchaseControl.objects.get(pk=CONTROL_KEY).register_state
    assert "outbox" not in state and state["history"]["site_after"]


def test_same_day_dirty_change_is_not_hidden_and_newer_hint_survives_ack(enabled):
    local = local_only()
    PaidPurchaseControl.objects.update_or_create(
        pk=CONTROL_KEY,
        defaults={
            "register_state": {
                "history": {"complete": True, "finished_at": timezone.now().isoformat()}
            }
        },
    )
    with patch("apps.core.tasks.sync_paid_purchase_source.delay"):
        mark_dirty([local.pk])

        def writer(payload):
            mark_dirty([local.pk])  # A later committed change during delivery.
            return ack(payload)

        result = sync_booking_register(
            client=EmptyHostaway(), writer=writer, revision=REVISION, max_batches=1
        )
    assert result["registered"] == 1
    state = PaidPurchaseControl.objects.get(pk=CONTROL_KEY).register_state
    assert str(local.pk) in state["dirty"]


def test_broker_failure_after_commit_does_not_undo_booking_and_hint_is_durable(
    enabled, django_capture_on_commit_callbacks
):
    local = local_only()
    with patch(
        "apps.core.tasks.sync_paid_purchase_source.delay",
        side_effect=RuntimeError("synthetic broker down"),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            local.normalized_status = "creating"
            local.save()
    local.refresh_from_db()
    assert local.normalized_status == "creating"
    assert str(local.pk) in PaidPurchaseControl.objects.get(pk=CONTROL_KEY).register_state["dirty"]


def test_rolled_back_booking_does_not_publish_an_on_commit_hint(
    enabled, django_capture_on_commit_callbacks
):
    local = local_only()
    with patch("apps.core.tasks.sync_paid_purchase_source.delay") as publish:
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(ValueError):
                with transaction.atomic():
                    local.normalized_status = "ready_for_hostaway"
                    local.save()
                    raise ValueError("rollback")
        assert not publish.called


def test_commit_failure_is_not_an_ack_or_a_secret_log(enabled):
    payload = make_batch(
        [build_record(document=raw(), charges=[charge()], revision=REVISION)], REVISION
    )
    connection = Mock()
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(side_effect=RuntimeError("synthetic-password-must-not-escape"))
    connection.execute.return_value.fetchone.return_value = [ack(payload)]
    connector = Mock(return_value=connection)
    with pytest.raises(RegisterTransportError, match="^register_writer_unavailable$"):
        send_batch(payload, connector=connector)
    assert connector.call_args.kwargs["sslmode"] == "verify-full"
    assert connector.call_args.kwargs["user"].startswith("ads_booking_register_ingest.")


def test_disabled_register_does_not_touch_the_database_or_transport(
    settings, django_assert_num_queries
):
    settings.ADS_BOOKING_REGISTER_ENABLED = False
    with django_assert_num_queries(0):
        assert sync_booking_register(writer=Mock()) == {"status": "disabled"}


def test_future_identity_issue_is_closed_until_both_release_switch_and_policy(settings):
    source = raw()
    before = build_record(document=source, charges=[charge()], revision=REVISION)
    assert before["booking"]["order_id"] is None
    assert not PaidPurchaseIdentity.objects.exists()
    PaidPurchaseControl.objects.create(
        pk=CONTROL_KEY,
        export_enabled=True,
        activation_start_at=timezone.datetime(2025, 1, 1, tzinfo=timezone.get_default_timezone()),
        data_use_authority_ref=MEASUREMENT_AUTHORITY,
        ad_user_data="granted",
    )
    still_closed = build_record(document=source, charges=[charge()], revision=REVISION)
    assert still_closed["booking"]["order_id"] is None
    settings.ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED = True
    issued = build_record(document=source, charges=[charge()], revision=REVISION)
    assert issued["booking"]["source_record_id"] == before["booking"]["source_record_id"]
    assert issued["aliases"][0]["alias_record_id"] == before["aliases"][0]["alias_record_id"]
    identity = PaidPurchaseIdentity.objects.get()
    assert issued["booking"]["order_id"] == identity.order_id and identity.owner == "feed"
    assert issued["booking"]["record_state"] == "purchase"
    assert not settings.ADS_PAID_SOURCE_EXPORT_ENABLED
    from apps.core.models import MarketingEventReceipt

    assert not MarketingEventReceipt.objects.exists()


def test_hostaway_after_id_history_beyond_100_has_no_silent_cutoff(enabled):
    import time

    from apps.core.booking_register_sync import _apply_progress, _next_batch

    class Pages:
        def _get_json(self, endpoint, params):
            params = dict(params)
            assert endpoint == "/reservations" and "sortOrder" not in params
            after = params.get("afterId", 99980000)
            rows = []
            for identity in range(after + 1, min(after + 21, 99980122)):
                item = raw()["result"]
                item["id"] = identity
                rows.append(item)
            return {"status": "success", "count": 121, "result": rows}

    state, written = (
        {"history": {"site_complete": True, "hostaway_pagination": HOSTAWAY_PAGINATION}},
        [],
    )
    with patch("apps.core.booking_register_sync.read_booking_charges", return_value=[]):
        for _ in range(8):
            records, progress = _next_batch(state, Pages(), REVISION, time.monotonic() + 60)
            written.extend(records)
            _apply_progress(state, progress)
    assert len(written) == len({r["booking"]["source_record_id"] for r in written}) == 121
    assert state["history"]["listing_index"] == 1


def test_remote_count_change_resets_only_unfinished_listing_without_claiming_completion(enabled):
    import time

    from apps.core.booking_register_sync import _next_batch

    state = {
        "history": {
            "site_complete": True,
            "hostaway_pagination": HOSTAWAY_PAGINATION,
            "after_id": 99980001,
            "seen": [99980001],
            "expected": 1,
        }
    }
    client = Mock()
    client._get_json.return_value = {"status": "success", "count": 2, "result": []}
    records, progress = _next_batch(state, client, REVISION, time.monotonic() + 60)
    assert records == [] and progress == {
        "history": {"site_complete": True, "hostaway_pagination": HOSTAWAY_PAGINATION}
    }


@pytest.mark.parametrize("fault", ["identity", "scope", "truncated"])
def test_untrustworthy_remote_page_cannot_advance_or_write_any_batch(enabled, fault):
    source = raw()["result"]
    if fault == "identity":
        source["id"] = False
    elif fault == "scope":
        source["listingMapId"] = 315815
    client = Mock()
    client._get_json.return_value = {
        "status": "success",
        "count": 1,
        "result": [] if fault == "truncated" else [source],
    }
    PaidPurchaseControl.objects.create(
        pk=CONTROL_KEY,
        register_state={
            "history": {"site_complete": True, "hostaway_pagination": HOSTAWAY_PAGINATION}
        },
    )
    writer = Mock()
    result = sync_booking_register(client=client, writer=writer, revision=REVISION)
    assert result["status"] == "deferred" and not writer.called
    state = PaidPurchaseControl.objects.get(pk=CONTROL_KEY).register_state
    assert (
        state["history"] == {"site_complete": True, "hostaway_pagination": HOSTAWAY_PAGINATION}
        and "outbox" not in state
    )


def test_bad_ack_leaves_exact_durable_batch_and_history_unadvanced(enabled):
    local_only()

    def writer(payload):
        result = ack(payload)
        result["canonical_mappings"] = []
        return result

    assert (
        sync_booking_register(client=EmptyHostaway(), writer=writer, revision=REVISION)["status"]
        == "deferred"
    )
    state = PaidPurchaseControl.objects.get(pk=CONTROL_KEY).register_state
    assert "outbox" in state and not state.get("history")


def test_existing_lease_excludes_another_collector(enabled):
    import uuid

    PaidPurchaseControl.objects.create(
        pk=CONTROL_KEY, lease=uuid.uuid4(), lease_until=timezone.now() + timedelta(minutes=1)
    )
    writer = Mock()
    assert sync_booking_register(client=EmptyHostaway(), writer=writer, revision=REVISION) == {
        "status": "busy"
    }
    assert not writer.called


def test_verified_site_capture_without_paid_hostaway_mirror_has_proven_zero_refunds():
    from apps.core.models import MarketingEventReceipt
    from tests.test_site_paid_purchase import document

    local, _, attempt = stay()
    original = MarketingEventReceipt.reference_hmac(f"payment-link-capture:{attempt.pk}")
    MarketingEventReceipt.objects.create(
        event_name="purchase", object_type="Reservation", object_reference_hash=original
    )
    value = build_record(local=local, document=document(local), charges=[], revision=REVISION)[
        "booking"
    ]
    assert value["financial_verified"] and value["eligibility_status"] == "eligible"
    assert value["order_id"] == original and value["refunded_total"] == "0"
    attempt.status = "partially_refunded"
    attempt.save()
    changed = build_record(local=local, document=document(local), charges=[], revision=REVISION)[
        "booking"
    ]
    assert not changed["financial_verified"] and changed["eligibility_status"] == "withheld"
    assert changed["refunded_total"] is None


@pytest.mark.parametrize("outcome", ["known_rejected", "unknown_commit", "success"])
def test_operator_rebuild_requires_pause_and_exact_atomic_rejection(settings, outcome):
    from apps.core.booking_register_sync import rebuild_rejected_outbox
    from apps.core.booking_register_transport import RegisterRejectedError

    payload = make_batch(
        [build_record(document=raw(), charges=[charge()], revision=REVISION)], REVISION
    )
    state = {
        "outbox": {"payload": payload, "progress": {"history": {"site_after": "never_applied"}}},
        "history": {"site_complete": False},
        "dirty": {"synthetic-key": 1},
    }
    control = PaidPurchaseControl.objects.create(pk=CONTROL_KEY, register_state=state)
    settings.ADS_BOOKING_REGISTER_ENABLED = False
    writer = Mock(return_value=ack(payload))
    if outcome == "known_rejected":
        writer.side_effect = RegisterRejectedError("INGEST_CONSTRAINT_OR_TYPE_REJECTED")
    elif outcome == "unknown_commit":
        writer.side_effect = RegisterTransportError("register_writer_unavailable")
    args = {
        "batch_id": payload["batch_id"],
        "digest": payload["source_digest"],
        "authority_ref": "site01-register-capture-fix-20261206",
        "writer": writer,
    }
    settings.ADS_BOOKING_REGISTER_ENABLED = True
    with pytest.raises(ValueError, match="register_repair_requires_pause"):
        rebuild_rejected_outbox(**args)
    settings.ADS_BOOKING_REGISTER_ENABLED = False
    if outcome == "unknown_commit":
        with pytest.raises(RegisterTransportError):
            rebuild_rejected_outbox(**args)
    else:
        rebuild_rejected_outbox(**args)
    control.refresh_from_db()
    final = control.register_state
    assert final["history"] == state["history"] and final["dirty"] == state["dirty"]
    assert ("outbox" in final) == (outcome != "known_rejected")
    if outcome == "known_rejected":
        assert final["rejected_batches"][0]["source_digest"] == payload["source_digest"]
    else:
        assert final["outbox"] == state["outbox"]
    assert control.lease is None


def test_rejected_sort_cursor_restarts_remote_only_without_touching_site_or_durable_outbox():
    import time

    from apps.core.booking_register_sync import _next_batch

    original = {
        "history": {
            "site_complete": True,
            "site_after": ["2026-12-01T00:00:00+00:00", "synthetic-local-key"],
            "listing_index": 0,
            "after_id": 99980020,
            "seen": [99980020],
            "expected": 153,
        },
        "outbox": {"synthetic": "unchanged"},
    }
    state = deepcopy(original)
    client = Mock()
    records, progress = _next_batch(state, client, REVISION, time.monotonic() + 60)
    assert records == [] and not client._get_json.called
    history = progress["history"]
    assert history["site_after"] == original["history"]["site_after"] and history["site_complete"]
    assert history["hostaway_pagination"] == HOSTAWAY_PAGINATION
    assert not set(history).intersection({"after_id", "seen", "expected"})
    assert state["outbox"] == original["outbox"]
