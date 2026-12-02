from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.integrations.hostaway.exceptions import HostawayResponseError
from apps.notifications.manual_current_stays import current_stays
from apps.notifications.models import ManualGuestMessage
from apps.properties.models import Property
from apps.reservations.morning_models import MorningStay

pytestmark = pytest.mark.django_db
NOW = datetime(2026, 12, 2, 4, tzinfo=UTC)


@pytest.fixture
def prop():
    return Property.objects.create(
        slug="current-test",
        name_ar="شقة تجريبية",
        name_en="Test unit",
        hostaway_listing_id=8001,
        hostaway_listing_map_id=8001,
        time_zone_name="Asia/Riyadh",
        check_in_time_start=15,
        check_out_time=12,
    )


def booking(identifier=1, **kwargs):
    return {
        "id": identifier,
        "listingMapId": 8001,
        "guestName": "ضيف تجريبي",
        "channelName": "Booking.com",
        "channelReservationId": "TEST-123",
        "status": "new",
        "arrivalDate": "2026-12-01",
        "departureDate": "2026-12-03",
        **kwargs,
    }


def client_for(rows):
    client = MagicMock()
    client.guest_stay_page.return_value = rows
    return client


def test_current_window_excludes_future_departed_and_cancelled(prop):
    client = client_for(
        [
            booking(),
            booking(2, status="cancelled"),
            booking(3, arrivalDate="2026-12-02"),
            booking(4, departureDate="2026-12-02", checkOutTime=6),
            booking(5, departureDate="2026-12-02", checkOutTime=8),
        ]
    )
    value = current_stays(client, now=NOW)
    assert {row["id"] for row in value["bookings"]} == {1, 5}
    assert value["complete"] and value["unresolved"] == 0
    client.guest_stay_page.assert_called_once_with(
        date(2026, 11, 30), date(2026, 12, 3), after_id=None
    )
    assert not ManualGuestMessage.objects.exists()


def test_casablanca_uses_existing_gmt_adapter_at_checkout_boundary(prop):
    prop.time_zone_name = "Africa/Casablanca"
    prop.save()
    client = client_for([booking(departureDate="2026-12-02", checkOutTime=5)])
    assert len(current_stays(client, now=NOW)["bookings"]) == 1
    assert not current_stays(client, now=NOW + timedelta(hours=1))["bookings"]


def test_linked_short_stay_uses_real_window_not_previous_night(prop):
    stay = MorningStay(
        property=prop,
        time_zone="Asia/Riyadh",
        status="paid",
        starts_at=NOW - timedelta(hours=1),
        ends_at=NOW + timedelta(hours=1),
        availability_evidence={"hostaway_morning": {"reservation_id": 1, "state": "confirmed"}},
    )
    remote = client_for([booking(departureDate="2026-12-02")])
    with patch.object(MorningStay.objects, "filter", return_value=[stay]):
        result = current_stays(remote, now=NOW)
        assert [row["id"] for row in result["bookings"]] == [1]
        remote.guest_stay_page.return_value = [booking(departureDate="2026-12-03")]
        assert current_stays(remote, now=NOW)["unresolved"] == 1


def test_all_pages_and_duplicate_cursor_protection(prop):
    client = MagicMock()
    client.guest_stay_page.side_effect = [
        [booking(i, status="cancelled") for i in range(1, 101)],
        [booking(101)],
    ]
    value = current_stays(client, now=NOW)
    assert value["complete"] and [x["id"] for x in value["bookings"]] == [101]
    assert client.guest_stay_page.call_args.kwargs["after_id"] == 100
    client.guest_stay_page.side_effect = [[booking(i) for i in range(1, 101)], [booking(100)]]
    with pytest.raises(HostawayResponseError):
        current_stays(client, now=NOW)


def test_missing_mapping_and_bad_time_are_reported_not_empty_success(prop):
    value = current_stays(
        client_for([booking(listingMapId=987), booking(2, checkOutTime="bad")]), now=NOW
    )
    assert value["unresolved"] == 2 and not value["bookings"]


def test_page_cap_is_explicitly_partial(prop):
    client = MagicMock()
    client.guest_stay_page.side_effect = [
        [booking(i, status="cancelled") for i in range(n * 100 + 1, n * 100 + 101)]
        for n in range(5)
    ]
    assert current_stays(client, now=NOW)["complete"] is False


def test_page_auto_loads_read_only_and_escapes_guest(client, settings, prop):
    settings.OPERATIONS_OWNER_ENFORCEMENT_ENABLED = False
    owner = get_user_model().objects.create_superuser(
        "current-owner", "owner@example.invalid", "test"
    )
    client.force_login(owner)
    remote = client_for([booking(guestName="<script>not-html</script>")])
    with (
        patch("apps.notifications.manual_guest_views.HostawayClient") as hostaway,
        patch("apps.notifications.manual_current_stays.timezone.now", return_value=NOW),
    ):
        hostaway.return_value.__enter__.return_value = remote
        response = client.get(reverse("notifications:guest_messages"))
    text = response.content.decode()
    assert response.status_code == 200
    assert "&lt;script&gt;not-html&lt;/script&gt;" in text
    assert reverse("notifications:guest_message_compose", args=[1]) in text
    assert not ManualGuestMessage.objects.exists()
    remote.get_reservation_invoice_data.assert_not_called()


def test_unavailable_is_visible_and_guest_cannot_trigger_source(client, settings):
    settings.OPERATIONS_OWNER_ENFORCEMENT_ENABLED = False
    url = reverse("notifications:guest_messages")
    with patch("apps.notifications.manual_guest_views.HostawayClient") as hostaway:
        assert client.get(url).status_code == 302
        hostaway.assert_not_called()
        owner = get_user_model().objects.create_superuser(
            "current-owner", "owner@example.invalid", "test"
        )
        client.force_login(owner)
        hostaway.return_value.__enter__.return_value.guest_stay_page.side_effect = (
            HostawayResponseError("failed")
        )
        response = client.get(url)
    assert response.context["current_error"] is True
    assert "تعذّر جلب الحجوزات الحالية" in response.content.decode()
