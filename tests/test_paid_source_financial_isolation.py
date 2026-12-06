"""A bad amount is a held record; an untrusted identity/scope invalidates the batch."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.utils import timezone

from apps.core.hostaway_paid_purchase import evaluate_source_record
from apps.core.paid_feed_models import (
    PaidPurchaseBatch,
    PaidPurchaseCandidate,
    PaidPurchaseControl,
    PaidPurchaseIdentity,
)
from apps.core.paid_feed_sync import summarize_rows, sync_site_paid_source
from apps.core.paid_source_identity import freeze_source_identity
from tests.test_hostaway_paid_source import charge, raw, release_control
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import source_settings  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]


def client_for_documents(documents):
    client = Mock()
    records = [charge(id=f"synthetic-{identity}", reservationId=identity) for identity in documents]
    client._get_json.side_effect = [
        {"status": "success", "count": len(records), "result": records},
        {"status": "success", "count": len(records), "result": []},
    ]
    client.get_paid_source_document.side_effect = lambda identity: documents[identity]
    return client


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("totalPrice", "-100", "invalid_source_financial_value"),
        ("totalPrice", "NaN", "invalid_source_financial_value"),
        ("totalPrice", "1E30", "invalid_source_financial_value"),
        ("totalPrice", "1000.00001", "invalid_source_financial_value"),
        ("totalPrice", None, "invalid_source_financial_value"),
        ("currency", "not-currency", "invalid_source_currency"),
    ],
)
def test_financial_error_is_explicit_without_replacement(field, value, reason):
    document = raw()
    document["result"][field] = value
    row = evaluate_source_record(99980001, document, [charge()])
    assert row["record_state"] == "withheld" and reason in row["withheld_reasons"]
    assert row["conversion_value"] is row["conversion_time"] is None
    assert row["currency_code"] == "" and not row["financial_verified"]
    assert row["hostaway_reservation_id"] == 99980001


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"id": 99980002}, "source_identity_mismatch"),
        ({"hostawayReservationId": 99980002}, "source_identity_mismatch"),
        ({"listingMapId": 511786}, "source_scope_mismatch"),
    ],
)
def test_identity_or_scope_error_is_never_hidden_by_bad_money(changes, reason):
    document = raw()
    document["result"].update(totalPrice="-100", **changes)
    with pytest.raises(ValueError, match=reason):
        evaluate_source_record(99980001, document, [charge()])


def test_invalid_financial_row_preserves_prior_review_identity_and_refund_history():
    previous = SimpleNamespace(
        record_state="purchase",
        order_id="f" * 40,
        conversion_time=timezone.now() - timedelta(days=1),
        conversion_value=1000,
        currency_code="SAR",
    )
    control = PaidPurchaseControl.objects.create(key="site-paid-purchase-v1")
    document = raw()
    document["result"]["totalPrice"] = "-100"
    row = evaluate_source_record(99980001, document, [charge()], previous=previous)
    freeze_source_identity(row, control)
    assert row["record_state"] == "restatement_pending" and row["order_id"] == previous.order_id
    assert row["conversion_time"] == previous.conversion_time
    row = evaluate_source_record(
        99980001,
        document,
        [charge(), charge(id="refund", type="refund", status="succeeded")],
        previous=previous,
    )
    freeze_source_identity(row, control)
    assert row["record_state"] == "retraction_pending" and row["order_id"] == previous.order_id
    assert row["conversion_value"] is None  # Never manufacture a Google adjustment.


def test_valid_row_and_invalid_money_commit_in_one_complete_batch():
    good, bad = raw(), deepcopy(raw())
    bad["result"].update(id=99980002, totalPrice="-100")
    result = sync_site_paid_source(
        client=client_for_documents({99980001: good, 99980002: bad}), source_revision="a" * 40
    )
    assert result["status"] == "complete" and result["candidate_count"] == 2
    assert result["summary"]["financial_verified"] == 1
    assert result["summary"]["direct_hostaway_only"]["count"] == 2
    invalid = PaidPurchaseCandidate.objects.get(hostaway_reservation_id=99980002)
    assert invalid.record_state == "withheld" and invalid.conversion_value is None
    assert not any(key.startswith("_") for key in invalid.__dict__ if key != "_state")


@pytest.mark.parametrize("change", [{"id": 99980003}, {"listingMapId": 511786}])
def test_group_error_keeps_checkpoint_and_does_not_commit_partial_snapshot(change):
    original = raw()
    assert (
        sync_site_paid_source(
            client=client_for_documents({99980001: original}), source_revision="a" * 40
        )["status"]
        == "complete"
    )
    before = PaidPurchaseBatch.objects.get()
    before.observed_at -= timedelta(days=1)
    before.save()
    bad = deepcopy(raw())
    bad["result"].update({"id": 99980002, "totalPrice": "-100", **change})
    result = sync_site_paid_source(
        client=client_for_documents({99980001: original, 99980002: bad}), source_revision="a" * 40
    )
    assert result["status"] == "failed"
    assert PaidPurchaseBatch.objects.count() == 1
    assert PaidPurchaseControl.objects.get().current_batch_id == before.pk


def test_direct_summary_does_not_mix_ota_or_infer_new_acquisition():
    direct = evaluate_source_record(99980001, raw(), [charge()])
    ota_doc = raw()
    ota_doc["result"].update(id=99980002, channelId=2018)
    ota = evaluate_source_record(99980002, ota_doc, [charge(reservationId=99980002)])
    summary = summarize_rows([direct, ota])
    assert summary["direct_hostaway_only"]["count"] == 1
    assert summary["direct_hostaway_only"]["financial_verified"] == 1
    assert summary["direct_hostaway_only"]["matching_contact_present"] == 1
    assert "origin_extension_unresolved" not in summary["withheld_reasons"]


def test_truncated_collection_fails_before_document_reads_and_keeps_checkpoint():
    assert (
        sync_site_paid_source(
            client=client_for_documents({99980001: raw()}), source_revision="a" * 40
        )["status"]
        == "complete"
    )
    previous = PaidPurchaseBatch.objects.get()
    previous.observed_at -= timedelta(days=1)
    previous.save()
    broken = Mock()
    broken._get_json.return_value = {"status": "success", "count": 1, "result": []}
    assert sync_site_paid_source(client=broken, source_revision="a" * 40)["status"] == "failed"
    broken.get_paid_source_document.assert_not_called()
    assert PaidPurchaseControl.objects.get().current_batch_id == previous.pk
    assert PaidPurchaseBatch.objects.count() == 1


def test_fatal_scope_rolls_back_new_canonical_identity_as_well_as_snapshot():
    release_control()
    assert (
        sync_site_paid_source(
            client=client_for_documents({99980001: raw()}), source_revision="a" * 40
        )["status"]
        == "complete"
    )
    original = PaidPurchaseIdentity.objects.get().pk
    batch = PaidPurchaseBatch.objects.get()
    batch.observed_at -= timedelta(days=1)
    batch.save()
    second, broken = deepcopy(raw()), deepcopy(raw())
    second["result"]["id"] = 99980002
    broken["result"].update(id=99980003, listingMapId=511786, totalPrice="-1")
    result = sync_site_paid_source(
        client=client_for_documents({99980001: raw(), 99980002: second, 99980003: broken}),
        source_revision="a" * 40,
    )
    assert result["status"] == "failed"
    assert list(PaidPurchaseIdentity.objects.values_list("pk", flat=True)) == [original]
    assert PaidPurchaseBatch.objects.count() == PaidPurchaseCandidate.objects.count() == 1


@pytest.mark.parametrize("state", ["withheld", "restatement_pending", "retraction_pending"])
def test_invalid_price_keeps_any_prior_opaque_identity_even_before_export(state):
    previous = SimpleNamespace(
        record_state=state,
        order_id="e" * 40,
        conversion_time=timezone.now(),
        conversion_value=1000,
        currency_code="SAR",
    )
    document = raw()
    document["result"]["totalPrice"] = "-100"
    row = evaluate_source_record(99980001, document, [charge()], previous=previous)
    freeze_source_identity(row, PaidPurchaseControl.objects.create(key="site-paid-purchase-v1"))
    assert row["order_id"] == previous.order_id and row["record_state"] == state
