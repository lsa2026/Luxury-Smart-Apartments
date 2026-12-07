import json
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import Client

from apps.notifications import direct_message_current as direct
from apps.notifications.direct_message_ownership import mark_new_relay
from tests.direct_peer_export import export
from tests.test_payment_request_source import fresh as payment_source_fixture  # noqa: F401
from tests.test_payment_request_source import journal, paid
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401

pytestmark = pytest.mark.django_db
KEY = "a" * 64
URL = "/integrations/payments/requests/source-authorization/"


@pytest.fixture
def fresh(request):
    return request.getfixturevalue("payment_source_fixture")


@pytest.fixture
def direct_enabled(settings):
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True


def read(row, **changes):
    body = {
        "contract_version": "site01-direct-source-1",
        "read_mode": "current",
        "source": "payment_request",
        "business_id": str(row.pk),
    } | changes
    return Client().post(
        URL,
        data=json.dumps(body),
        content_type="application/json",
        secure=True,
        HTTP_AUTHORIZATION="Bearer " + KEY,
    )


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
@pytest.mark.parametrize("kind", ["link", "receipt"])
def test_payment_current_actual_endpoint_without_root_or_caps(
    fresh, direct_enabled, settings, language, kind
):
    from apps.payments.payment_links import fingerprint

    reservation, request = fresh
    reservation.booking_intent.language = language
    reservation.booking_intent.save(update_fields=["language"])
    request.language = language
    request.fingerprint = fingerprint(reservation)
    request.save(update_fields=["language", "fingerprint"])
    if kind == "receipt":
        paid(reservation, request)
    row = journal(request, kind)
    with transaction.atomic():
        assert mark_new_relay(row, "payment_request", created=True)
    # The direct business path must not need any Root transport flags/history.
    settings.MESSAGE_PAYMENT_REQUEST_SOURCE_V2_ENABLED = False
    settings.MESSAGE_RECEIPTS_ENABLED = False
    with (
        patch("apps.reservations.message_receipts.fetch", side_effect=AssertionError("Root")),
        patch(
            "apps.reservations.website_attempts.bound_current",
            side_effect=AssertionError("Root history"),
        ),
    ):
        response = read(row)
    assert response.status_code == 200, response.content
    value = response.json()
    export(f"payment-{kind}-{language}", value)
    assert value["contract_version"] == direct.VERSION and value["state"] == "ready"
    assert len(value) == 13
    assert value["context"]["language"] == language
    assert value["facts"]["financial_conditions_verified"] is True
    assert value["facts"]["recipient_generation"] == 1
    assert "receipt_expectation" not in value["facts"]
    assert value["source_locator"]["source_ref"] == row.job_sha256


def test_payment_recipient_generation_cannot_mask_a_changed_contact(fresh, direct_enabled):
    reservation, request = fresh
    row = journal(request)
    with transaction.atomic():
        mark_new_relay(row, "payment_request", created=True)
    original = read(row).json()
    assert original["state"] == "ready"
    assert original["facts"]["recipient_generation"] == 1
    reservation.booking_intent.guest_phone = "+966500000999"
    reservation.booking_intent.save(update_fields=["guest_phone"])
    changed = read(row).json()
    assert changed["state"] == "source_changed"
    assert changed["facts"].get("recipient_generation") is None
    row.refresh_from_db()
    assert row.state == "pending" and row.request_id == ""
    assert not request.deliveries.exclude(pk=row.payment_request_delivery_id).exists()


def test_current_refuses_old_owner_and_pause_without_adopting(fresh, direct_enabled, settings):
    _, request = fresh
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    row = journal(request)
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    assert read(row).json()["state"] == "blocked"
    with transaction.atomic():
        mark_new_relay(row, "payment_request", created=True)
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    assert read(row).json()["state"] == "blocked"
    row.refresh_from_db()
    assert row.direct_transport["owner"] == "n8n_ycloud"


def test_paid_link_becomes_unavailable_without_payment_mutation(fresh, direct_enabled):
    reservation, request = fresh
    row = journal(request)
    with transaction.atomic():
        mark_new_relay(row, "payment_request", created=True)
    paid(reservation, request)
    response = read(row)
    assert response.status_code == 200 and response.json()["state"] == "source_changed"
    request.refresh_from_db()
    assert request.status == "paid"


def test_endpoint_rejects_mismatched_source_and_wrong_key(fresh, direct_enabled):
    _, request = fresh
    row = journal(request)
    assert read(row, source="extension_checkout").status_code == 400
    response = Client().post(
        URL,
        data=json.dumps(
            {
                "contract_version": "site01-direct-source-1",
                "read_mode": "current",
                "source": "payment_request",
                "business_id": str(row.pk),
            }
        ),
        content_type="application/json",
        secure=True,
        HTTP_AUTHORIZATION="Bearer " + "b" * 64,
    )
    assert response.status_code == 401
