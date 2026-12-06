"""Synthetic source/contacts only; no Hostaway writes, Ads upload or guest send."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.core.hostaway_paid_purchase import (
    apply_release_policy,
    evaluate_paid_booking,
    paid_record_time,
)
from apps.core.hostaway_paid_reader import read_riyadh_charges
from apps.core.marketing import prepare_purchase_event
from apps.core.models import MarketingEventReceipt
from apps.core.paid_feed_models import (
    PaidPurchaseCandidate,
    PaidPurchaseControl,
    PaidPurchaseIdentity,
)
from apps.core.paid_feed_sync import sync_site_paid_source
from apps.core.paid_source_identity import freeze_source_identity, source_record_key
from apps.payments.models import OfflinePaymentReceipt
from apps.payments.purchase_receipts import receipt_for
from apps.reservations.models import Reservation
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import document, source_settings, stay  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]


def raw():
    return {
        "status": "success",
        "result": {
            "id": 99980001,
            "listingMapId": 315814,
            "arrivalDate": "2026-12-01",
            "departureDate": "2026-12-03",
            "numberOfGuests": 2,
            "status": "modified",
            "channelId": 2000,
            "totalPrice": "1000",
            "currency": "SAR",
            "guestEmail": "synthetic+inquiry@gmail.com",
            "phone": "+16502530000",
        },
    }


def charge(**changes):
    value = {
        "id": "synthetic-charge-1",
        "reservationId": 99980001,
        "listingMapId": 315814,
        "type": "charge",
        "status": "paid",
        "amount": "1000",
        "currency": "SAR",
        "isManual": 0,
        "paymentProvider": "offline",
        "capturedAmount": "0",
        "chargeDate": "2026-01-01 12:30:00",
        "scheduledDate": "2029-01-01",
    }
    return {**value, **changes}


def release_control():
    return PaidPurchaseControl.objects.create(
        key="site-paid-purchase-v1",
        export_enabled=True,
        activation_start_at=datetime(2025, 1, 1, tzinfo=UTC),
        data_use_authority_ref="synthetic-specific-authority",
        ad_user_data="granted",
    )


@pytest.mark.parametrize("manual", [0, 1])
def test_paid_record_utc_and_no_synthetic_booking_or_bank_receipt(manual):
    row = evaluate_paid_booking(raw(), [charge(isManual=manual)])
    assert row["financial_verified"] and row["record_state"] == "purchase"
    assert row["conversion_time"] == datetime(2026, 1, 1, 12, 30, tzinfo=UTC)
    assert row["ad_user_data"] == row["ad_personalisation"] == "unknown"
    assert row["payment_basis"] == "hostaway_paid_record_utc"
    assert Reservation.objects.count() == OfflinePaymentReceipt.objects.count() == 0
    assert MarketingEventReceipt.objects.count() == 0


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"channelId": 2018}, "origin_not_verified"),
        ({"status": "cancelled"}, "reservation_not_active"),
        ({"isTest": 1}, "test_booking"),
        ({"listingMapId": 511786}, "listing_identity_mismatch"),
        ({"hostNote": "EXT01:11111111-1111-4111-8111-111111111111"}, "extension_not_new_booking"),
    ],
)
def test_origin_state_test_extension_and_market_exclusions(changes, reason):
    source = raw()
    source["result"].update(changes)
    row = evaluate_paid_booking(source, [charge()])
    assert not row["financial_verified"] and reason in row["withheld_reasons"]


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"amount": "999"}, "full_original_capture_not_verified"),
        ({"currency": "USD"}, "full_original_capture_not_verified"),
        ({"status": "pending"}, "full_original_capture_not_verified"),
        ({"chargeDate": None}, "paid_record_time_missing"),
        ({"chargeDate": "2026-01-01"}, "paid_record_time_missing"),
        ({"chargeDate": "2099-01-01 12:00:00"}, "paid_record_time_missing"),
    ],
)
def test_partial_unknown_and_missing_paid_time_have_no_schedule_fallback(changes, reason):
    row = evaluate_paid_booking(raw(), [charge(**changes)])
    assert not row["financial_verified"] and reason in row["withheld_reasons"]


def test_multiple_and_refund_are_held_and_correction_does_not_claim_google_retraction():
    current = evaluate_paid_booking(raw(), [charge()])
    previous = SimpleNamespace(**current)
    refund = charge(id="refund1", type="refund", status="succeeded")
    row = evaluate_paid_booking(raw(), [charge(), refund], previous=previous)
    assert row["record_state"] == "retraction_pending" and row["order_id"] == current["order_id"]
    assert not evaluate_paid_booking(raw(), [charge(), charge(id="second")])["financial_verified"]


def test_unknown_policy_never_freezes_proposed_feed_identity():
    control = PaidPurchaseControl.objects.create(key="site-paid-purchase-v1")
    row = evaluate_paid_booking(raw(), [charge()])
    apply_release_policy(row, control)
    freeze_source_identity(row, control)
    assert row["order_id"] == "" and row["record_state"] == "withheld"
    assert row["financial_verified"] and not PaidPurchaseIdentity.objects.exists()


def test_policy_signals_independent_and_denial_is_not_overwritten():
    control = release_control()
    row = evaluate_paid_booking(raw(), [charge()])
    apply_release_policy(row, control)
    assert row["ad_user_data"] == "granted" and row["ad_personalisation"] == "unknown"
    row["ad_user_data"] = "denied"
    control.ad_personalisation = "granted"
    apply_release_policy(row, control)
    assert row["ad_user_data"] == "denied" and row["ad_personalisation"] == "granted"
    assert row["record_state"] == "withheld"


def test_hostaway_then_site_join_retains_identity_and_blocks_only_browser_measurement():
    control = release_control()
    row = evaluate_paid_booking(raw(), [charge()])
    apply_release_policy(row, control)
    freeze_source_identity(row, control)
    identity = PaidPurchaseIdentity.objects.get()
    reservation, _, attempt = stay()
    reservation.hostaway_reservation_id = 99980001
    reservation.save()
    assert receipt_for(attempt) is None
    assert prepare_purchase_event(payment_attempt=attempt, reservation=reservation) == (None, None)
    assert MarketingEventReceipt.objects.count() == 0
    assert attempt.status == "succeeded"  # Payment and booking never reset.
    next_row = evaluate_paid_booking(document(reservation), [], reservation=reservation)
    apply_release_policy(next_row, control)
    freeze_source_identity(next_row, control)
    assert next_row["source_record_id"] == identity.source_record_id
    assert next_row["order_id"] == identity.order_id
    assert next_row["record_state"] == "restatement_pending"


def test_browser_first_preserves_exact_original_transaction_id():
    reservation, _, attempt = stay()
    receipt = receipt_for(attempt)
    control = release_control()
    row = evaluate_paid_booking(document(reservation), [], reservation=reservation)
    apply_release_policy(row, control)
    freeze_source_identity(row, control)
    identity = PaidPurchaseIdentity.objects.get()
    assert identity.owner == "website" and identity.order_id == receipt.object_reference_hash
    assert receipt_for(attempt).pk == receipt.pk and MarketingEventReceipt.objects.count() == 1


def test_complete_filtered_pagination_and_missing_or_duplicate_page_rejected():
    client = Mock()
    page = [charge(id=f"c-{i}") for i in range(100)]
    client._get_json.side_effect = [
        {"status": "success", "count": 101, "result": page},
        {"status": "success", "count": 101, "result": [charge(id="last")]},
        {"status": "success", "count": 101, "result": []},
    ]
    assert len(read_riyadh_charges(client)) == 101
    assert [dict(c.kwargs["params"])["offset"] for c in client._get_json.call_args_list] == [
        0,
        100,
        101,
    ]
    client._get_json.side_effect = [
        {"status": "success", "count": 2, "result": [charge(), charge()]}
    ]
    with pytest.raises(ValueError, match="incomplete"):
        read_riyadh_charges(client)
    client._get_json.side_effect = [{"status": "success", "count": 1, "result": []}]
    with pytest.raises(ValueError, match="incomplete"):
        read_riyadh_charges(client)


def test_filter_scope_count_drift_and_paid_time_offsets():
    client = Mock()
    client._get_json.return_value = {
        "status": "success",
        "count": 1,
        "result": [charge(listingMapId=511786)],
    }
    with pytest.raises(ValueError, match="scope"):
        read_riyadh_charges(client)
    assert paid_record_time("2026-01-01 15:30:00+03:00") == paid_record_time("2026-01-01 12:30:00")
    assert source_record_key("099980001") == source_record_key(99980001)


def test_hostaway_only_sync_and_removed_charge_recheck_without_fake_booking():
    client = Mock()
    client._get_json.side_effect = [
        {"status": "success", "count": 1, "result": [charge()]},
        {"status": "success", "count": 1, "result": []},
    ]
    client.get_reservation_invoice_data.return_value = raw()
    client.get_paid_source_document.side_effect = (
        lambda identity: client.get_reservation_invoice_data(identity)
    )
    release_control()
    result = sync_site_paid_source(client=client, source_revision="b" * 40)
    assert result["status"] == "complete"
    previous = PaidPurchaseCandidate.objects.get()
    assert previous.reservation_id is None and previous.hostaway_reservation_id == 99980001
    assert not Reservation.objects.exists()
    control = PaidPurchaseControl.objects.get()
    control.current_batch.observed_at -= timedelta(days=1)
    control.current_batch.save()
    client._get_json.side_effect = None
    client._get_json.return_value = {"status": "success", "count": 0, "result": []}
    changed = deepcopy(raw())
    changed["result"]["status"] = "cancelled"
    client.get_reservation_invoice_data.return_value = changed
    client.get_paid_source_document.side_effect = (
        lambda identity: client.get_reservation_invoice_data(identity)
    )
    assert sync_site_paid_source(client=client, source_revision="b" * 40)["status"] == "complete"
    current = PaidPurchaseControl.objects.get().current_batch.candidates.get()
    assert current.record_state == "retraction_pending" and current.order_id == previous.order_id
    assert client.get_reservation_invoice_data.call_count == 2


@pytest.mark.parametrize(
    "data,personal", [("unknown", "unknown"), ("granted", "denied"), ("denied", "granted")]
)
def test_csv_does_not_infer_one_signal_from_another(settings, data, personal):
    import csv
    import io

    from django.test import Client
    from django.urls import reverse

    from tests.test_site_paid_purchase import auth, client_for, enable_export

    control = release_control()
    control.ad_user_data, control.ad_personalisation = data, personal
    control.save()
    reservation, _, _ = stay()
    assert (
        sync_site_paid_source(client=client_for(reservation), source_revision="b" * 40)["status"]
        == "complete"
    )
    enable_export(settings)
    response = Client().get(reverse("paid_purchase_csv"), secure=True, HTTP_AUTHORIZATION=auth())
    assert response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(response.content.decode())))
    if data != "granted":
        assert rows == []
    else:
        assert len(rows) == 1 and rows[0]["Ad_Personalisation"] == "DENIED"
        assert rows[0]["Ad_User_Data"] == "GRANTED"


def test_known_refunded_card_cannot_be_overridden_by_hostaway_paid_summary():
    reservation, _, attempt = stay()
    attempt.status = "refunded"
    attempt.save()
    row = evaluate_paid_booking(
        document(reservation),
        [
            charge(
                reservationId=reservation.hostaway_reservation_id,
                amount=str(reservation.total_price),
            )
        ],
        reservation=reservation,
    )
    assert not row["financial_verified"] and row["record_state"] == "withheld"
    assert "unresolved_or_refunded_payment" in row["withheld_reasons"]
