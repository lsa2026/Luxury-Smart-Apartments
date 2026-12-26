"""Operations navigation and availability routing without a live booking."""

from datetime import timedelta
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.reservations import booking_workspace
from tests.test_booking_models_services import make_property

pytestmark = pytest.mark.django_db


@pytest.fixture
def operations(client, settings):
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    settings.DAY_USE08_ENABLED = True
    client.force_login(get_user_model().objects.create_superuser(username="workspace-owner"))
    return client


@pytest.fixture
def channel(monkeypatch):
    property_ = make_property()
    today = timezone.localdate()
    row = {
        "id": 90123111,
        "channelId": 2005,
        "channelName": "Booking.com",
        "status": "new",
        "listingMapId": property_.hostaway_listing_id,
        "arrivalDate": today.isoformat(),
        "departureDate": (today + timedelta(days=2)).isoformat(),
        "guestName": "Sample Guest",
        "channelReservationId": "sample-reference",
        "phone": "",
    }
    api = MagicMock()
    api.return_value.__enter__.return_value = api
    api.guest_contact_search_page.return_value = [row]
    api.get_paid_source_document.return_value = {"status": "success", "result": row}
    monkeypatch.setattr(booking_workspace, "HostawayClient", api)
    return api, row


def test_all_channels_with_history_and_follow_up(operations, channel):
    api, row = channel
    cancelled = {**row, "id": row["id"] + 1, "status": "cancelled", "channelName": "Airbnb"}
    api.guest_contact_search_page.return_value = [row, cancelled]
    response = operations.get(reverse("notifications:booking_list"))
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert [(item["source"], item["status"]) for item in response.context["bookings"]] == [
        ("Booking.com", "confirmed"),
        ("Airbnb", "cancelled"),
    ]
    assert len(response.context["bookings"]) == 2
    response = operations.get(reverse("notifications:channel_bookings"), {"view": "follow"})
    assert [item["id"] for item in response.context["bookings"]] == [row["id"]]
    response = operations.get(reverse("notifications:channel_booking_detail", args=[row["id"]]))
    assert response.status_code == 200
    assert "booking=" + str(row["id"]) in response.content.decode()
    api.write_reservation_contact.assert_not_called()


def test_active_tab_shows_only_confirmed_current_and_future_bookings(operations, channel):
    api, row = channel
    today = timezone.localdate()
    future = {
        **row,
        "id": row["id"] + 1,
        "arrivalDate": (today + timedelta(days=3)).isoformat(),
        "departureDate": (today + timedelta(days=4)).isoformat(),
        "channelName": "Airbnb",
    }
    departed = {
        **row,
        "id": row["id"] + 2,
        "arrivalDate": (today - timedelta(days=4)).isoformat(),
        "departureDate": (today - timedelta(days=1)).isoformat(),
    }
    api.guest_contact_search_page.return_value = [
        row,
        future,
        departed,
        {**row, "id": row["id"] + 3, "status": "cancelled"},
        {**row, "id": row["id"] + 4, "status": "pending"},
        {**row, "id": row["id"] + 5, "status": "checkedOut"},
    ]
    url = reverse("notifications:channel_bookings")
    page = operations.get(url, {"view": "active"})
    assert page.status_code == 200
    assert page.context["active_view"] == "active"
    assert [item["id"] for item in page.context["bookings"]] == [row["id"], future["id"]]
    filtered = operations.post(url, {"view": "active", "channel": "Airbnb"})
    assert [item["id"] for item in filtered.context["bookings"]] == [future["id"]]


def test_exact_search_keeps_scope_and_uses_signed_pagination(operations, channel, monkeypatch):
    api, row = channel
    monkeypatch.setattr(booking_workspace, "PAGE_LENGTH", 1)
    second = {**row, "id": row["id"] + 1}
    api.guest_contact_search_page.side_effect = [[row, second], [second]]
    url = reverse("notifications:channel_bookings")
    first = operations.post(url, {"query": "Sample"})
    token = first.context["cursor"]
    assert [item["id"] for item in first.context["bookings"]] == [row["id"]]
    mismatch = operations.post(url, {"query": "different", "cursor": token})
    assert mismatch.context["load_error"]
    continuation = operations.post(url, {"query": "Sample", "cursor": token})
    assert [item["id"] for item in continuation.context["bookings"]] == [second["id"]]
    api.guest_contact_search_page.assert_called_with(after_id=row["id"])


@pytest.mark.parametrize(
    "sort,expected",
    [("created_desc", [5, 1, 2, 6, 0]), ("created_asc", [2, 1, 5, 6, 0])],
)
def test_creation_date_sort_covers_every_source_page_and_keeps_filters(
    operations, channel, monkeypatch, sort, expected
):
    api, row = channel
    monkeypatch.setattr(booking_workspace, "PAGE_LENGTH", 2)
    first_id = row["id"]
    first_batch = [
        {**row, "updatedOn": "2026-12-26 18:42:23"},
        {**row, "id": first_id + 1, "reservationDate": "2026-11-08 09:00:00"},
        {**row, "id": first_id + 2, "reservationDate": "2026-10-08"},
    ]
    second_batch = [
        {
            **row,
            "id": first_id + 3,
            "guestName": "Other Guest",
            "reservationDate": "2026-12-01 19:00:00",
        },
        {
            **row,
            "id": first_id + 4,
            "status": "cancelled",
            "reservationDate": "2026-12-01 18:00:00",
        },
        {**row, "id": first_id + 5, "reservationDate": "2026-11-08T12:00:00+03:00"},
        {
            **row,
            "id": first_id + 6,
            "reservationDate": "not a date",
            "updatedOn": "2026-10-02 09:00:00",
        },
    ]
    api.guest_contact_search_page.side_effect = [first_batch, second_batch, []]
    url = reverse("notifications:channel_bookings")
    filters = {
        "sort": sort,
        "channel": "Booking",
        "query": "Sample",
        "view": "active",
        "listing": row["listingMapId"],
        "stay_kind": "overnight",
    }
    result = operations.post(url, filters)
    assert result.status_code == 200
    assert result.context["form"]["sort"].value() == sort
    html = result.content.decode()
    assert "تاريخ إنشاء الحجز · الأحدث أولًا" in html
    assert "تاريخ إنشاء الحجز · الأقدم أولًا" in html
    assert f"view=today&amp;sort={sort}" in html
    assert result.context["cursor"]
    invalid = operations.post(url, filters | {"sort": "", "cursor": result.context["cursor"]})
    assert invalid.context["load_error"]

    ids, undated_ids = [], []
    while True:
        for item in result.context["bookings"]:
            ids.append(item["id"] - first_id)
            if item["source_created_date"] is None:
                undated_ids.append(ids[-1])
        if not result.context.get("cursor"):
            break
        assert f'name="sort" value="{sort}"' in result.content.decode()
        result = operations.post(url, filters | {"cursor": result.context["cursor"]})
    assert ids == expected
    assert undated_ids == [6, 0]
    assert "تاريخ الإنشاء غير متاح" in result.content.decode()
    assert [
        call.kwargs.get("after_id") for call in api.guest_contact_search_page.call_args_list
    ] == [
        None,
        first_id + 2,
        first_id + 6,
    ]


def test_creation_date_sort_does_not_show_a_partial_source_scan(operations, channel):
    api, row = channel
    api.guest_contact_search_page.side_effect = [[row], [row]]
    result = operations.post(reverse("notifications:channel_bookings"), {"sort": "created_desc"})
    assert result.context["load_error"]
    assert "bookings" not in result.context


@pytest.mark.parametrize(
    "nights,start,end,target",
    [
        (1, "", "", "manual_booking_create"),
        (0, "08:30", "12:00", "morning_create"),
        (0, "11:00", "15:30", "day_use_create"),
    ],
)
def test_unified_booking_routes_without_creating_a_record(operations, nights, start, end, target):
    today = timezone.localdate()
    response = operations.post(
        reverse("notifications:unified_booking_create"),
        {
            "check_in": today.isoformat(),
            "check_out": (today + timedelta(days=nights)).isoformat(),
            "start_time": start,
            "end_time": end,
            "guests": 2,
        },
    )
    assert response.status_code == 302
    next_url = urlsplit(response.url)
    assert next_url.path == reverse(f"notifications:{target}")
    query = parse_qs(next_url.query)
    assert query["guests"] == ["2"]
    if nights:
        assert query["check_in"] == [today.isoformat()]
        assert "start_time" not in query
    else:
        assert query["date"] == [today.isoformat()]
        assert query["start_time"] == [start]
        assert query["end_time"] == [end]
    follow = operations.get(response.url)
    assert follow.status_code == 200
    if nights:
        assert today.isoformat() in follow.content.decode()
    else:
        assert follow.context["form"].initial["start_time"] == start
        assert follow.context["form"].initial["end_time"] == end


def test_rejects_reversed_hours_and_past_dates(operations):
    today = timezone.localdate()
    url = reverse("notifications:unified_booking_create")
    response = operations.post(
        url, {"check_in": today, "check_out": today, "start_time": "10:00", "end_time": "09:00"}
    )
    assert "end_time" in response.context["form"].errors
    response = operations.post(url, {"check_in": today - timedelta(days=1), "check_out": today})
    assert "check_in" in response.context["form"].errors
