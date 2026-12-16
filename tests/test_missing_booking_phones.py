"""Phone correction with a synthetic Hostaway provider and a real database claim."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import MagicMock, Mock

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.urls import reverse
from django.utils import timezone

from apps.integrations.hostaway.client import HostawayClient
from apps.integrations.hostaway.exceptions import HostawayTimeoutError
from apps.reservations.models import HostawayPhoneCorrection
from tests.test_booking_models_services import make_property

pytestmark = pytest.mark.django_db(transaction=True)
PHONE = "+12025550123"
OTHER_PHONE = "+12025550188"


@pytest.fixture
def operations(client, settings):
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    client.force_login(get_user_model().objects.create_superuser(username="phone-correction-owner"))
    return client


@pytest.fixture
def provider(monkeypatch):
    property_ = make_property()
    today = timezone.now().date()
    row = {
        "id": 90001234,
        "channelId": 2005,
        "channelName": "bookingcom",
        "status": "new",
        "listingMapId": property_.hostaway_listing_id,
        "arrivalDate": (today + timedelta(days=1)).isoformat(),
        "departureDate": (today + timedelta(days=4)).isoformat(),
        "guestName": "Synthetic Guest",
        "channelReservationId": "synthetic-booking",
        "phone": "",
    }
    mock = MagicMock()
    mock.return_value.__enter__.return_value = mock
    mock.missing_phone_search_page.return_value = [row]
    mock.get_paid_source_document.side_effect = lambda identifier: {
        "status": "success",
        "result": row.copy(),
    }
    mock.write_reservation_phone.side_effect = lambda identifier, phone: row.update(
        phone=phone, status="modified"
    )
    monkeypatch.setattr("apps.reservations.missing_booking_phones.HostawayClient", mock)
    return mock, row


def get_ticket(operations, channel=2005):
    response = operations.get(reverse("notifications:missing_booking_phones"), {"channel": channel})
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    return response.context["bookings"][0]["ticket"]


def submit(operations, ticket):
    return operations.post(
        reverse("notifications:missing_booking_phones"),
        {"ticket": ticket, "phone": "\u200e+1\u00a0(202) 555-0123"},
    )


@pytest.mark.parametrize("channel,name", [(2005, "bookingcom"), (2018, "airbnbOfficial")])
def test_list_and_save_once(operations, provider, channel, name):
    mock, row = provider
    row.update(channelId=channel, channelName=name)
    ticket = get_ticket(operations, channel)
    assert submit(operations, ticket).status_code == 302
    assert submit(operations, ticket).status_code == 302
    mock.missing_phone_search_page.assert_called_once_with(
        channel_id=channel, departure_start=timezone.now().date() - timedelta(days=1), after_id=None
    )
    mock.write_reservation_phone.assert_called_once_with(row["id"], phone=PHONE)
    assert HostawayPhoneCorrection.objects.get(pk=row["id"]).verified_at is not None


def test_list_filters_inquiry_other_channels_and_existing_phone(operations, provider):
    mock, row = provider
    mock.missing_phone_search_page.return_value = [
        row,
        {**row, "id": 90001235, "status": "inquiry"},
        {**row, "id": 90001236, "source": "Gathern"},
        {**row, "id": 90001237, "guestCountry": "SA", "phone": "٠٥٠ ١٢٣ ٤٥٦٧"},
        {**row, "id": 90001238, "listingMapId": 90123456},
        {key: value for key, value in {**row, "id": 90001239}.items() if key != "phone"},
    ]
    response = operations.get(reverse("notifications:missing_booking_phones"))
    assert [booking["id"] for booking in response.context["bookings"]] == [row["id"]]
    mock.write_reservation_phone.assert_not_called()


def test_last_read_preserves_a_number_just_added_elsewhere(operations, provider):
    mock, row = provider
    ticket = get_ticket(operations)
    mock.get_paid_source_document.side_effect = [
        {"status": "success", "result": row.copy()},
        {"status": "success", "result": {**row, "phone": OTHER_PHONE}},
    ]
    assert submit(operations, ticket).status_code == 302
    mock.write_reservation_phone.assert_not_called()
    assert not HostawayPhoneCorrection.objects.exists()


def test_timeout_after_write_is_reconciled_without_a_second_put(operations, provider):
    mock, row = provider

    def timeout_after_write(identifier, phone):
        row.update(phone=phone, status="modified")
        raise HostawayTimeoutError("synthetic timeout")

    mock.write_reservation_phone.side_effect = timeout_after_write
    ticket = get_ticket(operations)
    submit(operations, ticket)
    submit(operations, ticket)
    mock.write_reservation_phone.assert_called_once()
    assert HostawayPhoneCorrection.objects.get().verified_at is not None


def test_uncertain_write_is_never_repeated(operations, provider):
    mock, row = provider
    mock.write_reservation_phone.side_effect = HostawayTimeoutError("synthetic timeout")
    ticket = get_ticket(operations)
    submit(operations, ticket)
    submit(operations, ticket)
    mock.write_reservation_phone.assert_called_once()
    assert HostawayPhoneCorrection.objects.get().verified_at is None
    response = operations.get(reverse("notifications:missing_booking_phones"))
    assert response.context["bookings"][0]["needs_review"]


def test_changed_identity_and_invalid_ticket_do_not_write(operations, provider):
    mock, row = provider
    ticket = get_ticket(operations)
    row.update(departureDate=(timezone.now().date() + timedelta(days=5)).isoformat())
    submit(operations, ticket)
    submit(operations, "tampered")
    mock.write_reservation_phone.assert_not_called()
    assert not HostawayPhoneCorrection.objects.exists()


def test_checkout_cutoff_applies_to_list_and_previously_issued_ticket(
    operations, provider, monkeypatch
):
    mock, row = provider
    # The reservation's explicit noon checkout is at 09:00 UTC in Riyadh.
    row.update(arrivalDate="2026-12-15", departureDate="2026-12-16", checkOutTime=12)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 16, 8, 59, tzinfo=UTC))
    ticket = get_ticket(operations)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 16, 9, tzinfo=UTC))
    response = operations.get(reverse("notifications:missing_booking_phones"))
    assert response.context["bookings"] == []
    assert submit(operations, ticket).status_code == 302
    mock.write_reservation_phone.assert_not_called()


def test_requires_operations_access(client, provider):
    mock, _ = provider
    url = reverse("notifications:missing_booking_phones")
    assert client.get(url).status_code == 302
    client.force_login(get_user_model().objects.create_user(username="synthetic-guest"))
    assert client.get(url).status_code == 403
    mock.assert_not_called()


def test_hostaway_write_contains_only_phone_and_is_never_retried(settings):
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    with HostawayClient() as client:
        client._token_provider = Mock()
        client._token_provider.get_token.return_value = "synthetic-token"
        client._request_put = Mock(side_effect=HostawayTimeoutError("synthetic timeout"))
        with pytest.raises(HostawayTimeoutError):
            client.write_reservation_phone(90001234, phone=PHONE)
        client._request_put.assert_called_once_with(
            "/reservations/90001234", json_body={"phone": PHONE}, token="synthetic-token"
        )


def test_concurrent_operators_admit_one_write(operations, provider):
    if connection.vendor != "postgresql":
        pytest.skip("Requires the production concurrency engine")
    mock, row = provider
    ticket = get_ticket(operations)
    entered, release = Event(), Event()

    def slow_write(identifier, phone):
        entered.set()
        assert release.wait(10)
        row.update(phone=phone, status="modified")

    def first_submit():
        try:
            return submit(operations, ticket).status_code
        finally:
            close_old_connections()

    mock.write_reservation_phone.side_effect = slow_write
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(first_submit)
        try:
            assert entered.wait(10)
            assert submit(operations, ticket).status_code == 302
        finally:
            release.set()
        assert first.result(timeout=10) == 302
    mock.write_reservation_phone.assert_called_once()
    assert HostawayPhoneCorrection.objects.get().verified_at is not None
