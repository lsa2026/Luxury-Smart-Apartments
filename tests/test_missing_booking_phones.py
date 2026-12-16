"""Phone correction with a synthetic Hostaway provider and a real database claim."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import MagicMock, Mock

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.urls import reverse
from django.utils import timezone

from apps.integrations.hostaway.client import HostawayClient
from apps.integrations.hostaway.exceptions import (
    HostawayConfigurationError,
    HostawayNotFoundError,
    HostawayTimeoutError,
)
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
    mock.guest_contact_search_page.return_value = [row]
    mock.get_paid_source_document.side_effect = lambda identifier: {
        "status": "success",
        "result": row.copy(),
    }
    mock.write_reservation_contact.side_effect = lambda identifier, changes: row.update(
        **changes, status="modified"
    )
    monkeypatch.setattr("apps.reservations.missing_booking_phones.HostawayClient", mock)
    return mock, row


def get_ticket(operations):
    response = operations.get(reverse("notifications:missing_booking_phones"))
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    return response.context["bookings"][0]["ticket"]


def submit(operations, ticket):
    return operations.post(
        reverse("notifications:missing_booking_phones"),
        {"action": "save", "ticket": ticket, "phone": "\u200e+1\u00a0(202) 555-0123"},
    )


@pytest.mark.parametrize(
    "channel,name", [(2005, "bookingcom"), (2018, "airbnbOfficial"), (2000, "direct")]
)
def test_list_and_save_once(operations, provider, channel, name):
    mock, row = provider
    row.update(channelId=channel, channelName=name)
    ticket = get_ticket(operations)
    assert submit(operations, ticket).status_code == 302
    assert submit(operations, ticket).status_code == 302
    mock.guest_contact_search_page.assert_called_once_with(after_id=None)
    mock.write_reservation_contact.assert_called_once_with(row["id"], changes={"phone": PHONE})
    assert HostawayPhoneCorrection.objects.get(pk=row["id"]).verified_at is not None


def test_list_includes_all_sources_and_history_but_only_missing_phones(operations, provider):
    mock, row = provider
    mock.guest_contact_search_page.return_value = [
        row,
        {**row, "id": 90001235, "status": "inquiry"},
        {**row, "id": 90001236, "source": "Gathern", "channelId": 2000, "channelName": "direct"},
        {**row, "id": 90001237, "guestCountry": "SA", "phone": "٠٥٠ ١٢٣ ٤٥٦٧"},
        {**row, "id": 90001238, "listingMapId": 90123456},
        {key: value for key, value in {**row, "id": 90001239}.items() if key != "phone"},
        {**row, "id": 90001240, "arrivalDate": "2020-12-01", "departureDate": "2020-12-02"},
        {**row, "id": 90001241, "source": "LSA_MorningStay", "channelName": "direct"},
    ]
    response = operations.get(reverse("notifications:missing_booking_phones"))
    assert [booking["id"] for booking in response.context["bookings"]] == [
        row["id"],
        90001236,
        90001238,
        90001240,
        90001241,
    ]
    mock.write_reservation_contact.assert_not_called()


def test_last_read_preserves_a_number_just_added_elsewhere(operations, provider):
    mock, row = provider
    ticket = get_ticket(operations)
    mock.get_paid_source_document.side_effect = [
        {"status": "success", "result": row.copy()},
        {"status": "success", "result": {**row, "phone": OTHER_PHONE}},
    ]
    assert submit(operations, ticket).status_code == 302
    mock.write_reservation_contact.assert_not_called()
    assert not HostawayPhoneCorrection.objects.exists()


def test_timeout_after_write_is_reconciled_without_a_second_put(operations, provider):
    mock, row = provider

    def timeout_after_write(identifier, changes):
        row.update(**changes, status="modified")
        raise HostawayTimeoutError("synthetic timeout")

    mock.write_reservation_contact.side_effect = timeout_after_write
    ticket = get_ticket(operations)
    submit(operations, ticket)
    submit(operations, ticket)
    mock.write_reservation_contact.assert_called_once()
    assert HostawayPhoneCorrection.objects.get().verified_at is not None


def test_uncertain_write_is_never_repeated(operations, provider):
    mock, row = provider
    mock.write_reservation_contact.side_effect = HostawayTimeoutError("synthetic timeout")
    ticket = get_ticket(operations)
    submit(operations, ticket)
    submit(operations, ticket)
    mock.write_reservation_contact.assert_called_once()
    assert HostawayPhoneCorrection.objects.get().verified_at is None
    response = operations.get(reverse("notifications:missing_booking_phones"))
    assert response.context["bookings"][0]["needs_review"]


def test_late_readback_releases_claim_for_a_new_contact_edit(operations, provider):
    mock, row = provider
    mock.write_reservation_contact.side_effect = HostawayTimeoutError
    submit(operations, get_ticket(operations))
    assert HostawayPhoneCorrection.objects.get().verified_at is None
    row.update(phone=PHONE, status="modified")
    url = reverse("notifications:missing_booking_phones")
    editor = operations.get(url, {"booking": row["id"]}).context["edit"]
    assert not editor["needs_review"]
    mock.write_reservation_contact.side_effect = lambda identifier, changes: row.update(**changes)
    operations.post(url, {"action": "save", "ticket": editor["ticket"], "guestCity": "Riyadh"})
    assert mock.write_reservation_contact.call_count == 2
    mock.write_reservation_contact.assert_called_with(row["id"], changes={"guestCity": "Riyadh"})
    assert HostawayPhoneCorrection.objects.get().verified_at is not None


def test_changed_identity_and_invalid_ticket_do_not_write(operations, provider):
    mock, row = provider
    ticket = get_ticket(operations)
    row.update(departureDate=(timezone.now().date() + timedelta(days=5)).isoformat())
    submit(operations, ticket)
    submit(operations, "tampered")
    mock.write_reservation_contact.assert_not_called()
    assert not HostawayPhoneCorrection.objects.exists()


def test_lookup_by_hostaway_id_and_later_edit_keep_existing_phone(operations, provider):
    mock, row = provider
    ticket = get_ticket(operations)
    assert submit(operations, ticket).status_code == 302
    url = reverse("notifications:missing_booking_phones")
    results = operations.post(url, {"action": "lookup", "kind": "reference", "query": "٩٠٠٠١٢٣٤"})
    assert [booking["id"] for booking in results.context["bookings"]] == [row["id"]]
    assert mock.guest_contact_search_page.call_count == 1
    editor = operations.get(url, {"booking": row["id"]}).context["edit"]
    assert editor["phone_form"].initial["phone"] == PHONE
    response = operations.post(
        url,
        {
            "action": "save",
            "ticket": editor["ticket"],
            "phone": PHONE,
            "guestEmail": "updated@example.invalid",
            "guestAddress": "17 Test Street",
            "totalPrice": "1",
        },
    )
    assert response.status_code == 302
    mock.write_reservation_contact.assert_called_with(
        row["id"],
        changes={"guestEmail": "updated@example.invalid", "guestAddress": "17 Test Street"},
    )
    assert mock.write_reservation_contact.call_count == 2
    assert row["phone"] == PHONE


def test_lookup_by_phone_scans_across_pages_and_matches_whole_number(operations, provider):
    mock, row = provider
    same_suffix = {**row, "id": 90001235, "phone": "+442055550123"}
    row.update(phone=PHONE, source="Gathern")
    page = [{**same_suffix, "id": 1000 + pos} for pos in range(100)]
    mock.guest_contact_search_page.side_effect = [page, [row]]
    results = operations.post(
        reverse("notifications:missing_booking_phones"),
        {
            "action": "lookup",
            "kind": "phone",
            "query": "001 202 555 0123",
        },
    )
    assert [booking["id"] for booking in results.context["bookings"]] == [row["id"]]
    assert [c.kwargs["after_id"] for c in mock.guest_contact_search_page.call_args_list] == [
        None,
        1099,
    ]
    mock.write_reservation_contact.assert_not_called()


@pytest.mark.parametrize(
    "entered,country,expected",
    [
        ("٠٥٠\u200b ١٢٣ ٤٥٦٧", "", "+966501234567"),
        ("202 555 0123", "US", "+12025550123"),
        ("001 202 555 0123", "SA", "+12025550123"),
    ],
)
def test_contact_phone_uses_selected_phone_country_or_sa(
    operations, provider, entered, country, expected
):
    mock, row = provider
    row.update(guestCountry="MA")
    ticket = get_ticket(operations)
    url = reverse("notifications:missing_booking_phones")
    response = operations.post(
        url, {"action": "save", "ticket": ticket, "phone": entered, "guest_phone_country": country}
    )
    assert response.status_code == 302
    mock.write_reservation_contact.assert_called_once_with(row["id"], changes={"phone": expected})
    edit = operations.get(url, {"booking": row["id"]})
    assert "data-booking-contact-editor" in edit.content.decode()
    assert edit.context["edit"]["phone_form"].initial["guest_phone_country"] == (
        "SA" if expected.startswith("+966") else "US"
    )


def test_unified_phone_search_never_sends_phone_as_hostaway_id(operations, provider):
    mock, row = provider
    row.update(phone="+966501234567")
    url = reverse("notifications:missing_booking_phones")
    page = operations.post(url, {"action": "lookup", "kind": "auto", "query": "0501234567"})
    assert [o["id"] for o in page.context["bookings"]] == [row["id"]]
    mock.get_paid_source_document.assert_not_called()


def test_unified_search_keeps_local_lookup_and_classification(operations, provider):
    mock, _ = provider
    url = reverse("notifications:missing_booking_phones")
    page = operations.post(
        url, {"action": "lookup", "kind": "auto", "query": "Guest Name", "guest_type": "returning"}
    )
    assert page.url == reverse("notifications:booking_list") + "?q=Guest+Name&guest_type=returning"
    empty = operations.post(url, {"action": "lookup", "kind": "auto", "guest_type": "new"})
    assert empty.url == reverse("notifications:booking_list") + "?guest_type=new"
    mock.assert_not_called()


def test_phone_search_continues_across_the_bounded_scan_window(operations, provider):
    mock, row = provider
    row.update(phone=PHONE)
    mock.guest_contact_search_page.side_effect = [
        [{**row, "id": base + i, "phone": OTHER_PHONE} for i in range(100)]
        for base in (1000, 1100, 1200, 1300)
    ] + [[row]]
    url = reverse("notifications:missing_booking_phones")
    fields = {"action": "lookup", "kind": "phone", "query": PHONE}
    first = operations.post(url, fields)
    assert not first.context["bookings"]
    match = operations.post(url, {**fields, "continuation": first.context["continuation"]})
    assert [item["id"] for item in match.context["bookings"]] == [row["id"]]
    mock.guest_contact_search_page.assert_called_with(after_id=1399)


def test_search_exact_channel_reference_when_hostaway_id_not_found(operations, provider):
    mock, row = provider
    row.update(channelReservationId="910222")
    mock.get_paid_source_document.side_effect = HostawayNotFoundError
    response = operations.post(
        reverse("notifications:missing_booking_phones"),
        {
            "action": "lookup",
            "kind": "reference",
            "query": "910222",
        },
    )
    assert [booking["id"] for booking in response.context["bookings"]] == [row["id"]]


def test_editor_rejects_stale_snapshot_and_deleting_number(operations, provider):
    mock, row = provider
    row.update(phone=PHONE, guestEmail="existing@example.invalid")
    url = reverse("notifications:missing_booking_phones")
    ticket = operations.get(url, {"booking": row["id"]}).context["edit"]["ticket"]
    row.update(guestEmail="concurrent@example.invalid")
    assert (
        operations.post(
            url, {"action": "save", "ticket": ticket, "guestAddress": "new"}
        ).status_code
        == 302
    )
    ticket = operations.get(url, {"booking": row["id"]}).context["edit"]["ticket"]
    assert (
        operations.post(url, {"action": "save", "ticket": ticket, "phone": ""}).status_code == 302
    )
    mock.write_reservation_contact.assert_not_called()


def test_requires_operations_access(client, provider):
    mock, _ = provider
    url = reverse("notifications:missing_booking_phones")
    assert client.get(url).status_code == 302
    client.force_login(get_user_model().objects.create_user(username="synthetic-guest"))
    assert client.get(url).status_code == 403
    mock.assert_not_called()


def test_old_release_can_still_admit_phone_write_during_rollout():
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO reservations_hostawayphonecorrection "
            "(hostaway_reservation_id, started_at) VALUES (%s, %s)",
            [90001234, timezone.now()],
        )
    claim = HostawayPhoneCorrection.objects.get(pk=90001234)
    assert claim.expected_digest == ""
    assert claim.changed_fields == []
    assert claim.verified_at is None


def test_hostaway_write_allowlists_contact_and_is_never_retried(settings):
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    with HostawayClient() as client:
        client._token_provider = Mock()
        client._token_provider.get_token.return_value = "synthetic-token"
        client._request_put = Mock(side_effect=HostawayTimeoutError("synthetic timeout"))
        with pytest.raises(HostawayConfigurationError):
            client.write_reservation_contact(90001234, changes={"totalPrice": "1"})
        with pytest.raises(HostawayTimeoutError):
            client.write_reservation_contact(
                90001234, changes={"phone": PHONE, "guestCity": "Riyadh"}
            )
        client._request_put.assert_called_once_with(
            "/reservations/90001234",
            json_body={"phone": PHONE, "guestCity": "Riyadh"},
            token="synthetic-token",
        )


def test_concurrent_operators_admit_one_write(operations, provider):
    if connection.vendor != "postgresql":
        pytest.skip("Requires the production concurrency engine")
    mock, row = provider
    ticket = get_ticket(operations)
    entered, release = Event(), Event()

    def slow_write(identifier, changes):
        entered.set()
        assert release.wait(10)
        row.update(**changes, status="modified")

    def first_submit():
        try:
            return submit(operations, ticket).status_code
        finally:
            close_old_connections()

    mock.write_reservation_contact.side_effect = slow_write
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(first_submit)
        try:
            assert entered.wait(10)
            assert submit(operations, ticket).status_code == 302
        finally:
            release.set()
        assert first.result(timeout=10) == 302
    mock.write_reservation_contact.assert_called_once()
    assert HostawayPhoneCorrection.objects.get().verified_at is not None
