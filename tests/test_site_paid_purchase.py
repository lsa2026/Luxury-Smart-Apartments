import base64
import csv
import hashlib
import io
from datetime import timedelta
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.core.models import MarketingEventReceipt
from apps.core.paid_feed_models import PaidPurchaseBatch, PaidPurchaseCandidate, PaidPurchaseControl
from apps.core.paid_feed_sync import sync_site_paid_source
from apps.core.site_paid_purchase import evaluate_site_purchase, matching_hashes
from apps.payments.models import OfflinePaymentReceipt
from tests.test_manual_booking_operations_phase61 import owner
from tests.test_payment_link_purchase_receipts import paid
from tests.test_payment_link_revisions import collect
from tests.test_reservation_payment_links import isolated_settings, manual_stay  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]
IDS = count(99900101)
TEST_PASSWORD = "synthetic-password-not-production-1234567890"


@pytest.fixture(autouse=True)
def source_settings(settings):
    settings.HYPERPAY_ENVIRONMENT = "production"
    settings.ADS_PAID_SOURCE_SYNC_ENABLED = True
    settings.ADS_PAID_SOURCE_EXPORT_ENABLED = False


def stay(*, offline=False):
    if offline:
        reservation = manual_stay()
        request = attempt = None
    else:
        reservation, request, attempt = paid()
        reservation.total_price = attempt.amount
        intent = reservation.booking_intent
        intent.payment_amount_sar = attempt.amount
        intent.total_price = attempt.amount
        intent.save()
    reservation.is_test = False
    reservation.source_type = "direct_website"
    reservation.hostaway_reservation_id = next(IDS)
    reservation.hostaway_listing_map_id = 315814
    reservation.save()
    if offline:
        OfflinePaymentReceipt.objects.create(
            reservation=reservation,
            amount=reservation.total_price,
            currency=reservation.currency,
            method="bank_transfer",
            reference=f"synthetic-{reservation.pk}",
            received_at=timezone.now(),
            recorded_by=owner(),
            snapshot_digest="b" * 64,
        )
    return reservation, request, attempt


def document(reservation, **changes):
    result = {
        "id": reservation.hostaway_reservation_id,
        "listingMapId": 315814,
        "arrivalDate": reservation.check_in.isoformat(),
        "departureDate": reservation.check_out.isoformat(),
        "numberOfGuests": reservation.guests,
        "totalPrice": str(reservation.total_price),
        "currency": reservation.currency,
        "status": "new",
        "channelId": 2000,
        "guestEmail": "never-export-raw@example.invalid",
        "phone": "+16502530000",
    }
    result.update(changes)
    return {"status": "success", "result": result}


def client_for(reservation):
    client = Mock()
    client.get_reservation_invoice_data.return_value = document(reservation)
    client.get_paid_source_document.side_effect = (
        lambda identity: client.get_reservation_invoice_data(identity)
    )
    client._get_json.return_value = {"status": "success", "count": 0, "result": []}
    client.get_guest_charges.return_value = []
    return client


def test_verified_original_uses_current_capture_identity_without_receipt_creation():
    reservation, _, attempt = stay()
    with CaptureQueriesContext(connection) as queries:
        row = evaluate_site_purchase(reservation, document(reservation), [])
    assert row["financial_verified"] and row["record_state"] == "purchase"
    assert row["order_id"] == MarketingEventReceipt.reference_hmac(
        f"payment-link-capture:{attempt.pk}"
    )
    assert row["conversion_time"] == attempt.verified_at
    assert row["conversion_value"] == attempt.amount and row["currency_code"] == "SAR"
    assert row["ad_user_data"] == "unknown" and row["phone_sha256"]
    assert not MarketingEventReceipt.objects.exists()
    assert all(q["sql"].lstrip().upper().startswith("SELECT") for q in queries)


@pytest.mark.parametrize("status", ["prepared", "emitted", "blocked"])
def test_existing_transaction_state_preserved(status):
    reservation, _, _ = stay()
    identity = MarketingEventReceipt.reference_hmac(reservation.public_reference)
    receipt = MarketingEventReceipt.objects.create(
        event_name="purchase",
        object_type="Reservation",
        object_reference_hash=identity,
        status=status,
    )
    row = evaluate_site_purchase(reservation, document(reservation), [])
    receipt.refresh_from_db()
    assert row["order_id"] == identity and receipt.status == status


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"is_test": True}, "test_booking"),
        ({"source_type": "external_channel"}, "origin_not_verified"),
        ({"normalized_status": "cancelled"}, "reservation_not_active"),
    ],
)
def test_ineligible_booking_does_not_publish(change, reason):
    reservation, _, _ = stay()
    for key, value in change.items():
        setattr(reservation, key, value)
    row = evaluate_site_purchase(reservation, document(reservation), [])
    assert row["record_state"] == "withheld" and reason in row["withheld_reasons"]


def test_partial_or_multiple_captures_are_not_new_full_bookings():
    reservation, _, attempt = stay()
    attempt.amount -= Decimal(1)
    attempt.save()
    assert not evaluate_site_purchase(reservation, document(reservation), [])["financial_verified"]
    collect(reservation, "1")
    assert (
        "ambiguous_multiple_financial_sources"
        in evaluate_site_purchase(reservation, document(reservation), [])["withheld_reasons"]
    )


def test_offline_actual_received_time_is_preserved_not_charge_schedule():
    reservation, _, _ = stay(offline=True)
    receipt = reservation.offline_payment_receipt
    charges = [
        {
            "reservationId": reservation.hostaway_reservation_id,
            "type": "charge",
            "status": "paid",
            "chargeDate": "2026-01-01 10:00:00",
            "scheduledDate": "2027-01-01",
        }
    ]
    row = evaluate_site_purchase(reservation, document(reservation), charges)
    assert row["financial_verified"] and row["conversion_time"] == receipt.received_at
    assert row["payment_basis"] == "owner_recorded_received_at" and row["order_id"].startswith(
        "ha-"
    )


def test_extension_marker_and_refund_keep_original_private_identity():
    reservation, _, _ = stay()
    previous = SimpleNamespace(
        record_state="purchase",
        order_id="f" * 40,
        conversion_time=timezone.now(),
        conversion_value=reservation.total_price,
        currency_code="SAR",
    )
    doc = document(reservation, hostNote="EXT01:11111111-1111-4111-8111-111111111111")
    row = evaluate_site_purchase(reservation, doc, [])
    assert "extension_not_new_booking" in row["withheld_reasons"]
    row = evaluate_site_purchase(
        reservation,
        document(reservation),
        [
            {
                "reservationId": reservation.hostaway_reservation_id,
                "type": "refund",
                "status": "succeeded",
            }
        ],
        previous=previous,
    )
    assert row["record_state"] == "retraction_pending" and row["order_id"] == previous.order_id


def test_source_identity_mismatch_raises_instead_of_seeding_another_booking():
    reservation, _, _ = stay()
    with pytest.raises(ValueError, match="source_identity_mismatch"):
        evaluate_site_purchase(reservation, document(reservation, id=99999), [])


def test_contacts_scanned_without_upd_cookie_but_never_grant_consent():
    email, phone = matching_hashes("First.Last@gmail.com", "+16502530000")
    assert email == hashlib.sha256(b"firstlast@gmail.com").hexdigest()
    assert phone == hashlib.sha256(b"+16502530000").hexdigest()
    assert matching_hashes("masked@guest.booking.com", "0501234567") == ("", "")


@pytest.mark.parametrize(
    "raw,normalized",
    [
        ("Cloudy.Sanfrancisco+shopping@gmail.com", "cloudysanfrancisco@gmail.com"),
        ("First.Last+trip@googlemail.com", "firstlast@googlemail.com"),
        ("user.name+NYC@Example.com", "user.name+nyc@example.com"),
        (" fi rst.last+tag@gmail.com ", "firstlast@gmail.com"),
    ],
)
def test_data_manager_email_normalization(raw, normalized):
    assert matching_hashes(raw, "")[0] == hashlib.sha256(normalized.encode()).hexdigest()


def test_daily_batch_commits_once_and_has_no_raw_contact_replica():
    reservation, _, _ = stay()
    client = client_for(reservation)
    result = sync_site_paid_source(client=client, source_revision="c" * 40)
    assert result["status"] == "complete" and result["summary"]["financial_verified"] == 1
    again = sync_site_paid_source(client=client, source_revision="c" * 40)
    assert again["status"] == "already_current" and client._get_json.call_count == 1
    assert PaidPurchaseBatch.objects.count() == PaidPurchaseCandidate.objects.count() == 1
    assert not MarketingEventReceipt.objects.exists()
    row = PaidPurchaseCandidate.objects.get()
    assert "@" not in row.email_sha256 and len(row.phone_sha256) == 64


def test_failed_refresh_preserves_last_success_checkpoint():
    reservation, _, _ = stay()
    client = client_for(reservation)
    assert sync_site_paid_source(client=client, source_revision="c" * 40)["status"] == "complete"
    prior = PaidPurchaseBatch.objects.get()
    prior.observed_at -= timedelta(days=1)
    prior.save()
    client._get_json.side_effect = RuntimeError("private-provider-body-never-log")
    failed = sync_site_paid_source(client=client, source_revision="c" * 40)
    control = PaidPurchaseControl.objects.get()
    assert failed == {"status": "failed", "code": "source_read_or_validation_failed"}
    assert control.current_batch_id == prior.pk and PaidPurchaseBatch.objects.count() == 1


def auth():
    return "Basic " + base64.b64encode(f"google-paid-source:{TEST_PASSWORD}".encode()).decode()


def enable_export(settings):
    settings.ADS_PAID_SOURCE_EXPORT_ENABLED = True
    settings.ADS_PAID_SOURCE_PASSWORD_SHA256 = hashlib.sha256(TEST_PASSWORD.encode()).hexdigest()


def test_export_is_closed_by_default_without_database_access(django_assert_num_queries):
    with django_assert_num_queries(0):
        response = Client().get(reverse("paid_purchase_csv"), secure=True)
    assert response.status_code == 404 and response["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize(
    "header", ["", "Bearer bad", "Basic !", "Basic " + base64.b64encode(b"wrong:password").decode()]
)
def test_basic_auth_rejected_before_database_read(settings, django_assert_num_queries, header):
    enable_export(settings)
    with django_assert_num_queries(0):
        response = Client().get(
            reverse("paid_purchase_csv"), secure=True, HTTP_AUTHORIZATION=header
        )
    assert response.status_code == 401


def test_csv_has_only_current_minimal_fields_and_independent_personalisation(settings):
    PaidPurchaseControl.objects.create(
        key="site-paid-purchase-v1",
        data_use_authority_ref="synthetic-owner-authority",
        ad_user_data="granted",
        export_enabled=True,
        activation_start_at=timezone.now() - timedelta(days=1),
    )
    reservation, _, _ = stay()
    assert (
        sync_site_paid_source(client=client_for(reservation), source_revision="c" * 40)["status"]
        == "complete"
    )
    control = PaidPurchaseControl.objects.get()
    control.export_enabled = True
    control.activation_start_at = timezone.now() - timedelta(days=1)
    control.save()
    enable_export(settings)
    response = Client().get(reverse("paid_purchase_csv"), secure=True, HTTP_AUTHORIZATION=auth())
    assert response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(response.content.decode())))
    assert len(rows) == 1 and set(rows[0]) == {
        "Order_ID",
        "Conversion_Time",
        "Value",
        "Currency",
        "Email",
        "Phone",
        "Ad_User_Data",
        "Ad_Personalisation",
    }
    assert rows[0]["Ad_User_Data"] == "GRANTED" and rows[0]["Ad_Personalisation"] == ""
    assert rows[0]["Value"] == "1250.0000"
    head = Client().head(reverse("paid_purchase_csv"), secure=True, HTTP_AUTHORIZATION=auth())
    assert head.status_code == 200 and head.content == b""
    assert int(head["Content-Length"]) == len(response.content)
    wire = response.content.decode()
    for forbidden in (
        reservation.public_reference,
        str(reservation.hostaway_reservation_id),
        reservation.booking_intent.guest_email,
        reservation.booking_intent.guest_phone,
    ):
        assert forbidden not in wire
    assert Client().get(reverse("paid_purchase_csv"), HTTP_AUTHORIZATION=auth()).status_code == 404
    assert (
        Client()
        .get(reverse("paid_purchase_csv") + "?booking=1", secure=True, HTTP_AUTHORIZATION=auth())
        .status_code
        == 400
    )
    control.activation_start_at = timezone.now() + timedelta(days=1)
    control.save()
    limited = Client().get(reverse("paid_purchase_csv"), secure=True, HTTP_AUTHORIZATION=auth())
    assert list(csv.DictReader(io.StringIO(limited.content.decode()))) == []
    control.current_batch.observed_at -= timedelta(days=2)
    control.current_batch.save()
    assert (
        Client()
        .get(reverse("paid_purchase_csv"), secure=True, HTTP_AUTHORIZATION=auth())
        .status_code
        == 503
    )
