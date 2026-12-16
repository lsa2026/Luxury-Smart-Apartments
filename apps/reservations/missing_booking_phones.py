"""Operations-only phone corrections for the verified Hostaway scenario 01 channels."""

import json
from datetime import date, timedelta

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.http import require_http_methods

from apps.accounts.access import operations_access_required
from apps.core.phone_numbers import InvalidPhoneNumber, normalize_booking_phone
from apps.integrations.hostaway.client import HostawayClient
from apps.integrations.hostaway.exceptions import HostawayError, HostawayResponseError
from apps.notifications.invoice_forms import plain
from apps.notifications.services.audit import record_audit
from apps.notifications.services.invoice_search import stored_phone
from apps.properties.models import Property

from .models import HostawayPhoneCorrection
from .services.stay_lifecycle import property_checkout_datetime

CHANNELS = {
    2005: ("Booking.com", {"bookingcom", "booking.com", "booking"}),
    2018: ("Airbnb", {"airbnbofficial", "airbnb"}),
}
CONFIRMED_STATUSES = {"new", "modified", "confirmed"}
EXCLUDED_SOURCES = {"gathern", "lsa_morningstay", "lsa_dayuse"}
TICKET_SALT = "hostaway-missing-booking-phones.v1"


class PhoneCorrectionForm(forms.Form):
    ticket = forms.CharField(max_length=1024, widget=forms.HiddenInput)
    phone = forms.CharField(
        max_length=96,
        label="رقم جوال الضيف",
        widget=forms.TextInput(attrs={"type": "tel", "dir": "ltr", "autocomplete": "off"}),
    )

    def clean_phone(self):
        try:
            return normalize_booking_phone(self.cleaned_data["phone"])
        except InvalidPhoneNumber:
            raise forms.ValidationError(
                "أدخل رقم جوال صحيحًا مع رمز الدولة للأرقام الدولية."
            ) from None


def _eligible_identity(row, channel, properties):
    listing = row.get("listingMapId")
    phone = row.get("phone")
    if (
        type(row.get("id")) is not int
        or not 0 < row["id"] <= 2**63 - 1
        or row.get("channelId") != channel
        or plain(row.get("channelName")).casefold() not in CHANNELS[channel][1]
        or plain(row.get("status")).casefold() not in CONFIRMED_STATUSES
        or type(listing) is not int
        or listing not in properties
        or "phone" not in row
        or (phone is not None and not isinstance(phone, str))
        or any(
            plain(row.get(key)).casefold() in EXCLUDED_SOURCES
            for key in ("source", "originalChannel")
        )
    ):
        return None
    try:
        arrival = date.fromisoformat(row["arrivalDate"])
        departure = date.fromisoformat(row["departureDate"])
    except (KeyError, TypeError, ValueError):
        return None
    hour = row.get("checkOutTime")
    if hour is not None and (type(hour) is not int or not 0 <= hour <= 24):
        return None
    if departure <= arrival or timezone.now() >= property_checkout_datetime(
        properties[listing], departure, checkout_hour=hour
    ):
        return None
    guest_keys = (
        "channelReservationId",
        "guestName",
        "guestFirstName",
        "guestLastName",
        "guestEmail",
    )
    return [row["id"], channel, listing, arrival.isoformat(), departure.isoformat()] + [
        plain(row.get(key)) for key in guest_keys
    ]


def _phone(row):
    for value in (row["phone"], row.get("guestPhone")):
        if isinstance(value, str) and value.strip():
            existing = stored_phone({**row, "phone": value})
            if existing:
                return existing
            try:
                return normalize_booking_phone(value)
            except InvalidPhoneNumber:
                pass
    return ""


def _identity_digest(identity):
    return salted_hmac(TICKET_SALT, json.dumps(identity), algorithm="sha256").hexdigest()


def _properties():
    result = {}
    ambiguous = set()
    for property_ in Property.objects.filter(hostaway_is_active=True):
        identifiers = {property_.hostaway_listing_id, property_.hostaway_listing_map_id}
        for identifier in identifiers - {None, 0}:
            if identifier in result:
                ambiguous.add(identifier)
            result[identifier] = property_
    return {identifier: item for identifier, item in result.items() if identifier not in ambiguous}


def _read_current(client, reservation_id):
    document = client.get_paid_source_document(reservation_id)
    row = document.get("result") if isinstance(document, dict) else None
    if not isinstance(row, dict) or document.get("status") != "success":
        raise HostawayResponseError("Could not verify the reservation contact.")
    if row.get("id") != reservation_id:
        raise HostawayResponseError("Reservation contact identity does not match.")
    return row


def _correct(request, client, ticket, phone):
    channel = ticket["channel"]
    reservation_id = ticket["id"]
    properties = _properties()
    before = _read_current(client, reservation_id)
    identity = _eligible_identity(before, channel, properties)
    if not identity or not constant_time_compare(_identity_digest(identity), ticket["digest"]):
        return "changed"
    if existing := _phone(before):
        return "already_saved" if existing == phone else "changed"

    # Commit the unique claim before the network write. A process exit or a lost
    # response keeps the claim in place and cannot produce a second write.
    with transaction.atomic(durable=True):
        correction, created = HostawayPhoneCorrection.objects.get_or_create(
            hostaway_reservation_id=reservation_id
        )
        if not created:
            return "needs_review"
        record_audit(
            request=request,
            action="hostaway_guest_phone_correction_started",
            object_type="hostaway_reservation",
            object_reference=str(reservation_id),
            summary="Authorized operations phone correction.",
        )

    try:
        current = _read_current(client, reservation_id)
    except HostawayError:
        correction.delete()
        return "unavailable"
    if _eligible_identity(current, channel, properties) != identity:
        correction.delete()
        return "changed"
    if existing := _phone(current):
        correction.delete()
        return "already_saved" if existing == phone else "changed"

    try:
        client.write_reservation_phone(reservation_id, phone=phone)
    except HostawayError:
        # A transport failure does not tell us whether Hostaway applied the change.
        pass
    try:
        after = _read_current(client, reservation_id)
    except HostawayError:
        return "needs_review"
    if _eligible_identity(after, channel, properties) != identity or _phone(after) != phone:
        return "needs_review"
    HostawayPhoneCorrection.objects.filter(pk=correction.pk).update(verified_at=timezone.now())
    return "saved"


def _submit(request):
    form = PhoneCorrectionForm(request.POST)
    channel = next(iter(CHANNELS))
    result = "invalid"
    if form.is_valid() and settings.HOSTAWAY_LIVE_BOOKING_ENABLED:
        try:
            ticket = signing.loads(form.cleaned_data["ticket"], salt=TICKET_SALT, max_age=900)
            if ticket["actor"] == str(request.user.pk) and ticket["channel"] in CHANNELS:
                channel = ticket["channel"]
                with HostawayClient() as client:
                    result = _correct(request, client, ticket, form.cleaned_data["phone"])
        except signing.BadSignature:
            result = "changed"
        except HostawayError:
            result = "unavailable"
    notices = {
        "saved": "تم التحقق من حفظ الجوال في Hostaway.",
        "already_saved": "هذا الرقم محفوظ بالفعل في Hostaway.",
        "changed": "تغيّرت بيانات الحجز أو انتهت صلاحية القائمة. راجع الحجز في القائمة الحالية.",
        "needs_review": "تعذّر تأكيد الحفظ. راجع الجوال مباشرة في Hostaway قبل أي تغيير آخر.",
        "unavailable": "تعذّرت قراءة الحجز من Hostaway. حدّث القائمة وحاول مجددًا.",
        "invalid": "أدخل رقم جوال صالحًا. استخدم رمز الدولة للأرقام الدولية.",
    }
    if result in {"saved", "already_saved"}:
        messages.success(request, notices[result])
    else:
        messages.error(request, notices[result])
    return redirect(f"{reverse('notifications:missing_booking_phones')}?channel={channel}")


@transaction.non_atomic_requests
@operations_access_required
@require_http_methods(["GET", "POST"])
def missing_booking_phones(request):
    if request.method == "POST":
        return _submit(request)
    filters = forms.Form(request.GET)
    filters.fields["channel"] = forms.TypedChoiceField(
        choices=[(identifier, item[0]) for identifier, item in CHANNELS.items()],
        coerce=int,
        required=False,
    )
    filters.fields["after"] = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    channel = next(iter(CHANNELS))
    rows, next_id, load_error = [], None, False
    if filters.is_valid():
        channel = filters.cleaned_data["channel"] or channel
        try:
            with HostawayClient() as client:
                rows = client.missing_phone_search_page(
                    channel_id=channel,
                    departure_start=timezone.now().date() - timedelta(days=1),
                    after_id=filters.cleaned_data["after"],
                )
            next_id = rows[-1]["id"] if len(rows) == 50 else None
        except HostawayError:
            load_error = True
    else:
        load_error = True

    properties = _properties()
    attempted = set(
        HostawayPhoneCorrection.objects.filter(pk__in=[row["id"] for row in rows]).values_list(
            "pk", flat=True
        )
    )
    bookings = []
    for row in rows:
        identity = _eligible_identity(row, channel, properties)
        if identity is None or _phone(row):
            continue
        bookings.append(
            {
                "id": row["id"],
                "name": plain(row.get("guestName"))[:160],
                "property": properties[row["listingMapId"]],
                "arrival": date.fromisoformat(identity[3]),
                "departure": date.fromisoformat(identity[4]),
                "needs_review": row["id"] in attempted,
                "ticket": signing.dumps(
                    {
                        "actor": str(request.user.pk),
                        "id": row["id"],
                        "channel": channel,
                        "digest": _identity_digest(identity),
                    },
                    salt=TICKET_SALT,
                ),
            }
        )
    return render(
        request,
        "admin/reservations/missing_booking_phones.html",
        {
            "bookings": bookings,
            "channels": [(identifier, item[0]) for identifier, item in CHANNELS.items()],
            "channel": channel,
            "next_id": next_id,
            "load_error": load_error,
            "writes_enabled": settings.HOSTAWAY_LIVE_BOOKING_ENABLED,
        },
    )
