"""Read-only current Hostaway stays for the manual message picker."""

from datetime import date, datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.integrations.hostaway.exceptions import HostawayResponseError
from apps.integrations.hostaway.reservation_validators import normalize_hostaway_reservation_status
from apps.notifications.invoice_forms import plain
from apps.notifications.manual_guest_presentation import guest_language, platform_label
from apps.notifications.manual_guest_source import local_at
from apps.properties.models import Property
from apps.reservations.day_use_models import DayUseStay
from apps.reservations.models import Reservation
from apps.reservations.morning_models import MorningStay


def _window(row, prop, now, linked):
    # Short stays reserve inventory on a different night. Their linked actual
    # stay window is authoritative, never the inventory arrival/departure.
    if linked:
        if len(linked) != 1:
            raise ValueError("Ambiguous short stay")
        stay = linked[0]
        key = "hostaway_morning" if isinstance(stay, MorningStay) else "hostaway_day_use"
        if (
            stay.property_id != prop.pk
            or stay.time_zone != prop.time_zone_name
            or stay.status == "cancelled"
            or stay.availability_evidence[key].get("state") != "confirmed"
        ):
            raise ValueError("Unverified short stay")
        start = local_at(stay.starts_at, stay.time_zone)
        inventory_start, inventory_end = (
            (start.date() - timedelta(days=1), start.date())
            if isinstance(stay, MorningStay)
            else (stay.inventory_arrival_date, stay.inventory_departure_date)
        )
        if (row.get("arrivalDate"), row.get("departureDate")) != (
            inventory_start.isoformat(),
            inventory_end.isoformat(),
        ):
            raise ValueError("Changed short-stay inventory")
        return (
            local_at(stay.starts_at, stay.time_zone),
            local_at(stay.ends_at, stay.time_zone),
            local_at(now, stay.time_zone),
        )
    local = local_at(now, prop.time_zone_name)
    arrival = date.fromisoformat(row["arrivalDate"])
    departure = date.fromisoformat(row["departureDate"])
    in_hour = row.get("checkInTime")
    out_hour = row.get("checkOutTime")
    if in_hour is None:
        in_hour = prop.display_check_in_hour
        if in_hour is None:
            in_hour = prop.check_in_time_start
    if out_hour is None:
        out_hour = prop.display_check_out_hour
        if out_hour is None:
            out_hour = prop.check_out_time
    if any(type(h) is not int or not 0 <= h <= 24 for h in (in_hour, out_hour)):
        raise ValueError("Unverified stay hours")
    start = datetime.combine(arrival, time.min, local.tzinfo) + timedelta(hours=in_hour)
    end = datetime.combine(departure, time.min, local.tzinfo) + timedelta(hours=out_hour)
    if end <= start:
        raise ValueError("Invalid stay window")
    return start, end, local


def current_stays(client, *, now=None):
    """Bounded full pagination, no import, booking mutation or message preparation."""
    now = now or timezone.now()
    properties = {}
    for prop in Property.objects.all():
        for identifier in {prop.hostaway_listing_map_id, prop.hostaway_listing_id} - {None, 0}:
            properties.setdefault(identifier, []).append(prop)
    results, seen, cursor, unresolved = [], set(), None, 0
    complete = False
    for _ in range(5):
        rows = client.guest_stay_page(
            now.date() - timedelta(days=2), now.date() + timedelta(days=1), after_id=cursor
        )
        linked = {}
        identifiers = [row.get("id") for row in rows if type(row.get("id")) is int]
        local_languages = {
            item.hostaway_reservation_id: item.booking_intent.guest_language
            for item in Reservation.objects.filter(
                hostaway_reservation_id__in=identifiers
            ).select_related("booking_intent")
            if item.booking_intent_id
        }
        for model, key in ((MorningStay, "hostaway_morning"), (DayUseStay, "hostaway_day_use")):
            for stay in model.objects.filter(
                **{f"availability_evidence__{key}__reservation_id__in": identifiers}
            ):
                identifier = stay.availability_evidence[key]["reservation_id"]
                linked.setdefault(identifier, []).append(stay)
        for row in rows:
            identifier = row.get("id")
            if type(identifier) is not int or identifier <= 0 or identifier in seen:
                raise HostawayResponseError("Invalid current-stay page identities")
            seen.add(identifier)
            if normalize_hostaway_reservation_status(plain(row.get("status"))) not in {
                "confirmed",
                "modified",
                "awaiting_payment",
            }:
                continue
            matches = properties.get(row.get("listingMapId"), [])
            if len(matches) != 1:
                unresolved += 1
                continue
            prop = matches[0]
            try:
                start, end, local = _window(row, prop, now, linked.get(identifier, []))
            except (ValueError, TypeError, KeyError, ValidationError):
                unresolved += 1
                continue
            if not start <= local < end:
                continue
            results.append(
                {
                    "id": identifier,
                    "guest_name": plain(row.get("guestName"))[:160]
                    or " ".join(
                        filter(
                            None,
                            (plain(row.get("guestFirstName")), plain(row.get("guestLastName"))),
                        )
                    )[:160],
                    "listing_name": prop.name_ar or prop.name_en,
                    "reference": plain(
                        row.get("confirmationCode") or row.get("channelReservationId")
                    )[:100],
                    "platform": plain(row.get("channelName") or row.get("source"))[:80],
                    "platform_label": platform_label(row.get("channelName") or row.get("source")),
                    "guest_language": guest_language(
                        row.get("guestLocale")
                        or (linked[identifier][0].guest_language if linked.get(identifier) else "")
                        or local_languages.get(identifier)
                    )[1],
                    "check_in": start.strftime("%Y-%m-%d %H:%M"),
                    "check_out": end.strftime("%Y-%m-%d %H:%M"),
                    "timezone": prop.time_zone_name,
                }
            )
        if len(rows) < 100:
            complete = True
            break
        cursor = rows[-1]["id"]
    return {
        "bookings": sorted(results, key=lambda item: (item["check_out"], item["id"])),
        "checked_at": now,
        "complete": complete,
        "unresolved": unresolved,
    }
