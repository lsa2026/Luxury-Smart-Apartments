"""Actual DTO/client and manual admin paths; synthetic providers and local DB only."""

import json
from dataclasses import replace
from unittest.mock import patch

import httpx
import pytest
from django.test import Client
from django.urls import reverse

from apps.core.direct_ads_identity_contract import append_marker, parse_marker
from apps.integrations.hostaway.client import HostawayClient
from apps.notifications.models import AuditLog, EmailDelivery
from apps.payments.models import PaymentAttempt, PaymentRequestDelivery, ReservationPaymentRequest
from apps.payments.payment_links import issue_request
from apps.reservations.manual_bookings import (
    create_manual_booking_in_hostaway,
    recheck_manual_booking_draft,
)
from apps.reservations.models import BookingIntent, Reservation
from apps.reservations.services.hostaway_booking import HostawayBookingService
from tests.test_booking_models_services import make_availability, make_quote
from tests.test_hostaway_booking_phase5 import TokenStub, client_request
from tests.test_manual_booking_operations_phase61 import FakeAvailabilityService
from tests.test_manual_guest_language import RevalidatedAvailability, guest_fields, make_draft
from tests.test_reservation_payment_links import accounting_sender, isolated_settings  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]
_request = httpx.Client.request


class LocalProviderHTTP(httpx.Client):
    request = _request

    def __init__(self, handler):
        super().__init__(
            base_url="https://api.hostaway.com/v1", transport=httpx.MockTransport(handler)
        )


def identity():
    return {
        "contract_version": "site01-hostaway-purchase-identity-1",
        "site_alias": "a" * 64,
        "order_id": "b" * 40,
    }


@pytest.mark.parametrize(
    "note", ["", "EXT01:11111111-1111-4111-8111-111111111111", "GUEST01:KNOWN"]
)
def test_real_client_preserves_existing_markers_and_accepts_guest_kind(note, settings):
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    dto = replace(client_request(), host_note=append_marker(note, identity()))
    posts = []

    def provider(request):
        posts.append(json.loads(request.content))
        from tests.test_hostaway_booking_phase5 import reservation_response

        return httpx.Response(200, json=reservation_response(dto))

    with LocalProviderHTTP(provider) as http:
        client = HostawayClient(client=http, token_provider=TokenStub())
        assert client.create_reservation_with_price_details(dto).snapshot.reservation_id == 77001
    assert len(posts) == 1 and posts[0]["hostNote"] == dto.host_note
    assert parse_marker(posts[0]["hostNote"]) == identity()


@pytest.mark.parametrize(
    "note",
    [
        "arbitrary guest note",
        "ADS01:v1:bad",
        "GUEST01:OTHER",
        "GUEST01:NEW\nGUEST01:KNOWN",
        "GUEST01:NEW\nplain text",
        "\n" + append_marker("", identity()),
        append_marker("", identity()) + "\n" + append_marker("", identity()),
        append_marker("EXT01:invalid", identity()),
    ],
)
def test_invalid_host_notes_still_fail_before_any_http(note, settings):
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    posts = []
    with LocalProviderHTTP(lambda r: posts.append(r)) as http:
        client = HostawayClient(client=http, token_provider=TokenStub())
        with pytest.raises(ValueError, match="extension_marker_invalid"):
            client.create_reservation_with_price_details(replace(client_request(), host_note=note))
    assert posts == []


def ready_draft(settings):
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    settings.HOSTAWAY_DIRECT_CHANNEL_ID = 2000
    settings.ADS_HOSTAWAY_IDENTITY_ENABLED = True
    # Model an ordinary admin booking; no checkout/provider call is made here.
    settings.HYPERPAY_ENVIRONMENT = "live"
    draft = make_draft()
    draft.property.hostaway_listing_map_id = 315814
    draft.property.save(update_fields=["hostaway_listing_map_id"])
    client = Client()
    client.force_login(draft.created_by)
    url = reverse("notifications:manual_booking_detail", args=[draft.pk])
    assert client.post(url, guest_fields(draft)).status_code == 302
    draft.refresh_from_db()
    assert draft.status == "ready_for_payment"
    return draft, client, url


def provider_response(request):
    body = json.loads(request.content)
    assert request.method == "POST" and request.url.path == "/v1/reservations"
    assert parse_marker(body["hostNote"])
    return httpx.Response(
        200,
        json={
            "status": "success",
            "result": {
                "id": 77001,
                "listingMapId": body["listingMapId"],
                "channelId": 2000,
                "status": "new",
                "arrivalDate": body["arrivalDate"],
                "departureDate": body["departureDate"],
                "numberOfGuests": body["numberOfGuests"],
                "currency": body["currency"],
                "totalPrice": body["totalPrice"],
                "paymentStatus": "unpaid",
            },
        },
    )


@pytest.mark.parametrize(
    "action",
    [
        "create_hostaway_and_request_payment",
        "create_hostaway_and_request_accounting_link",
        "create_hostaway_only",
    ],
)
def test_all_three_choices_create_once_through_real_dto_and_route_payment(action, settings):
    draft, browser, url = ready_draft(settings)
    html = browser.get(url).content.decode()
    assert 'value="create_hostaway_only"' in html
    fake_mail = accounting_sender(settings)
    posts = []

    def provider(request):
        posts.append(request)
        return provider_response(request)

    with LocalProviderHTTP(provider) as http:
        service = HostawayBookingService(
            client=HostawayClient(client=http, token_provider=TokenStub()),
            availability_service=RevalidatedAvailability(),
        )
        with (
            patch(
                "apps.reservations.operations_views.create_manual_booking_in_hostaway",
                side_effect=lambda **kw: create_manual_booking_in_hostaway(
                    **kw, booking_service=service
                ),
            ),
            patch("apps.notifications.services.accounting_email.EmailMessage") as mail,
        ):
            mail.return_value = fake_mail
            response = browser.post(url, {"action": action})
        assert response.status_code == 302
        reservation = Reservation.objects.get()
        assert response.url == reverse("notifications:booking_detail", args=[reservation.pk])
        assert (
            create_manual_booking_in_hostaway(draft_id=draft.pk, booking_service=service).code
            == "already_created"
        )
    assert len(posts) == 1
    assert BookingIntent.objects.count() == Reservation.objects.count() == 1
    assert reservation.payment_status == "unpaid" and reservation.hostaway_reservation_id == 77001
    assert not PaymentAttempt.objects.exists()
    draft.refresh_from_db()
    assert draft.status == "booked_awaiting_payment"
    if action == "create_hostaway_and_request_payment":
        assert (
            ReservationPaymentRequest.objects.count() == PaymentRequestDelivery.objects.count() == 1
        )
        fake_mail.send.assert_not_called()
    elif action == "create_hostaway_and_request_accounting_link":
        assert not ReservationPaymentRequest.objects.exists()
        fake_mail.send.assert_called_once()
        assert EmailDelivery.objects.filter(message_type="manual_payment_link_request").exists()
    else:
        assert not ReservationPaymentRequest.objects.exists()
        assert not PaymentRequestDelivery.objects.exists()
        fake_mail.send.assert_not_called()
        assert not EmailDelivery.objects.exists()
        assert AuditLog.objects.filter(action="manual_booking.payment_deferred").exists()
        # The unpaid booking stays eligible for the normal later collection path.
        assert issue_request(reservation.pk).status == "open"


def test_pre_send_validation_records_zero_attempt_and_can_resume_same_intent(settings):
    draft, _, _ = ready_draft(settings)
    posts = []
    from apps.reservations.services.reservation_payloads import build_hostaway_reservation_request

    with LocalProviderHTTP(lambda r: (posts.append(r), provider_response(r))[1]) as http:
        service = HostawayBookingService(
            client=HostawayClient(client=http, token_provider=TokenStub()),
            availability_service=RevalidatedAvailability(),
        )

        def invalid(*args, **kwargs):
            return replace(build_hostaway_reservation_request(*args, **kwargs), host_note="invalid")

        with patch(
            "apps.reservations.services.hostaway_booking.build_hostaway_reservation_request",
            side_effect=invalid,
        ):
            assert (
                create_manual_booking_in_hostaway(draft_id=draft.pk, booking_service=service).code
                == "hostaway_payload_invalid"
            )
        reservation = Reservation.objects.get()
        operation = reservation.hostaway_operations.get(operation_type="create_reservation")
        assert operation.status == "blocked" and operation.attempt_count == 0 and posts == []
        original_identity = operation.ads_context["identity"]
        assert (
            create_manual_booking_in_hostaway(draft_id=draft.pk, booking_service=service).code
            == "created"
        )
        operation.refresh_from_db()
        assert (
            operation.attempt_count == 1 and operation.ads_context["identity"] == original_identity
        )
    assert len(posts) == 1 and BookingIntent.objects.count() == 1


@pytest.mark.parametrize("with_remote_id", [False, True])
def test_uncertain_creation_and_historical_recheck_never_create_second_intent_or_post(
    settings, with_remote_id
):
    draft, browser, url = ready_draft(settings)
    posts = []

    def provider(request):
        posts.append(request)
        raise httpx.ReadTimeout("synthetic timeout")

    with LocalProviderHTTP(provider) as http:
        service = HostawayBookingService(
            client=HostawayClient(client=http, token_provider=TokenStub()),
            availability_service=RevalidatedAvailability(),
        )
        assert (
            create_manual_booking_in_hostaway(draft_id=draft.pk, booking_service=service).code
            == "hostaway_create_uncertain"
        )
        if with_remote_id:
            # An identifier alone must not turn an unresolved/mismatched create
            # response into a confirmed stay.
            reservation = Reservation.objects.get()
            reservation.hostaway_reservation_id = 77001
            reservation.save(update_fields=["hostaway_reservation_id"])
        availability = FakeAvailabilityService(make_availability(draft.property))
        assert (
            recheck_manual_booking_draft(
                draft_id=draft.pk, actor=draft.created_by, availability_service=availability
            ).code
            == "creation_requires_review"
        )
        assert availability.requests == []
        # Model the historical UI recheck that replaced quote_id before this fix.
        draft.quote = make_quote(draft.property)
        draft.save(update_fields=["quote", "updated_at"])
        assert (
            create_manual_booking_in_hostaway(draft_id=draft.pk, booking_service=service).code
            == "creation_requires_review"
        )
        with patch(
            "apps.reservations.operations_views.create_manual_booking_in_hostaway",
            side_effect=lambda **kw: create_manual_booking_in_hostaway(
                **kw, booking_service=service
            ),
        ):
            assert browser.post(url, {"action": "create_hostaway_only"}).status_code == 302
    assert len(posts) == 1 and BookingIntent.objects.count() == Reservation.objects.count() == 1
    operation = Reservation.objects.get().hostaway_operations.get(
        operation_type="create_reservation"
    )
    assert operation.status == "unknown" and operation.attempt_count == 1
    assert not ReservationPaymentRequest.objects.exists()
