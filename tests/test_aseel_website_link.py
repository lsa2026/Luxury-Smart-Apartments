import hashlib
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.payments.aseel_website_link import LOOKUP_HEADER
from apps.payments.models import PaymentAttempt
from apps.reservations.models import BookingModificationRequest, Reservation
from apps.reservations.services.hostaway_booking import prepare_local_reservation
from tests.test_hostaway_booking_phase5 import make_intent
from tests.test_payment_request_source import fresh  # noqa: F401
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401

pytestmark = pytest.mark.django_db
KEY = "6" * 64
TRANSACTION = "LSA-" + "abcd" * 8


@pytest.fixture
def endpoint(settings):
    settings.ASEEL_WEBSITE_LINK_KEY_SHA256 = hashlib.sha256(KEY.encode()).hexdigest()
    return reverse("integrations:aseel_website_payment_link")


def post(endpoint, payload=None, *, key=KEY, secure=True):
    return Client(enforce_csrf_checks=True).post(
        endpoint,
        data=payload if payload is not None else {"merchant_transaction_id": TRANSACTION},
        content_type="application/json",
        secure=secure,
        headers={LOOKUP_HEADER: key},
    )


def make_attempt(reservation, **changes):
    return PaymentAttempt.objects.create(
        **(
            {
                "booking_intent": reservation.booking_intent,
                "merchant_transaction_id": TRANSACTION,
                "provider": "hyperpay",
                "status": PaymentAttempt.Status.SUCCEEDED,
                "verified_at": timezone.now(),
                "idempotency_key": uuid4().hex,
                "amount": reservation.total_price,
                "currency": "SAR",
            }
            | changes
        )
    )


@pytest.mark.parametrize("source", ["checkout", "payment_link", "modification"])
def test_exact_reference_returns_only_confirmed_reservation(endpoint, fresh, source):  # noqa: F811
    reservation, payment_request = fresh
    changes = {}
    if source == "payment_link":
        changes["payment_request"] = payment_request
    if source == "modification":
        modification = BookingModificationRequest.objects.create(
            reservation=reservation,
            request_type=BookingModificationRequest.RequestType.EXTEND_STAY,
            old_check_in=reservation.check_in,
            old_check_out=reservation.check_out,
            old_guests=reservation.guests,
            old_total=reservation.total_price,
            currency="SAR",
            idempotency_key=uuid4().hex,
            session_key_hash="a" * 64,
            expires_at=reservation.booking_intent.expires_at,
        )
        changes["modification_request"] = modification
    make_attempt(reservation, **changes)

    with CaptureQueriesContext(connection) as queries:
        response = post(endpoint)
    assert response.status_code == 200
    assert response.json() == {
        "transactionId": TRANSACTION,
        "confirmed": True,
        "reservationId": str(reservation.hostaway_reservation_id),
    }
    assert queries.captured_queries
    assert all(q["sql"].lstrip().upper().startswith("SELECT ") for q in queries.captured_queries)
    assert response["Cache-Control"] == "private, no-store"
    assert LOOKUP_HEADER in {key.strip() for key in response["Vary"].split(",")}


def test_unauthorized_and_invalid_inputs_never_read_booking_data(endpoint, settings):
    with CaptureQueriesContext(connection) as queries:
        assert post(endpoint, key="7" * 64).status_code == 401
        assert post(endpoint, secure=False).status_code == 404
        assert Client().get(endpoint, secure=True).status_code == 405
        assert (
            post(endpoint, b'{"merchant_transaction_id":"' + b"X" * 260 + b'"}').status_code == 413
        )
        assert (
            post(
                endpoint, b'{"merchant_transaction_id":"one","merchant_transaction_id":"two"}'
            ).status_code
            == 400
        )
        assert post(endpoint, {"merchant_transaction_id": " " + TRANSACTION}).status_code == 400
        assert (
            post(endpoint, {"merchant_transaction_id": TRANSACTION, "extra": "field"}).status_code
            == 400
        )
        settings.ASEEL_WEBSITE_LINK_KEY_SHA256 = ""
        assert post(endpoint).status_code == 404
    assert not queries.captured_queries


def test_false_for_case_mismatch_and_unverified_attempt(endpoint, fresh):  # noqa: F811
    reservation, _ = fresh
    attempt = make_attempt(reservation)
    for transaction_id in ("LSA-" + "ABCD" * 8, "LSA-" + "f" * 32):
        assert post(endpoint, {"merchant_transaction_id": transaction_id}).json() == {
            "confirmed": False
        }
    for changes in (
        {"status": PaymentAttempt.Status.PENDING},
        {"status": PaymentAttempt.Status.SUCCEEDED, "verified_at": None},
        {
            "status": PaymentAttempt.Status.SUCCEEDED,
            "verified_at": timezone.now(),
            "provider": "offline",
        },
    ):
        PaymentAttempt.objects.filter(pk=attempt.pk).update(**changes)
        assert post(endpoint).json() == {"confirmed": False}


def test_rejects_unconfirmed_or_test_reservation_and_conflicting_link(endpoint, fresh):  # noqa: F811
    reservation, payment_request = fresh
    attempt = make_attempt(reservation)
    for changes in (
        {"is_test": True},
        {"is_test": False, "normalized_status": Reservation.Status.CREATE_UNKNOWN},
    ):
        Reservation.objects.filter(pk=reservation.pk).update(**changes)
        assert post(endpoint).json() == {"confirmed": False}
    Reservation.objects.filter(pk=reservation.pk).update(
        normalized_status=Reservation.Status.CONFIRMED
    )
    other = prepare_local_reservation(make_intent(property_obj=reservation.property))
    other.hostaway_reservation_id = 77001
    other.normalized_status = Reservation.Status.CONFIRMED
    other.save(update_fields=["hostaway_reservation_id", "normalized_status"])
    PaymentAttempt.objects.filter(pk=attempt.pk).update(
        payment_request=payment_request, booking_intent=other.booking_intent
    )
    assert post(endpoint).json() == {"confirmed": False}
