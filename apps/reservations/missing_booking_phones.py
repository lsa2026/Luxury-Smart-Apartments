"""Manage the contact details of reservations held by the channel manager."""

import json
import re
import unicodedata
from datetime import date
from urllib.parse import urlencode

import phonenumbers
from django import forms
from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.http import require_http_methods

from apps.accounts.access import operations_access_required
from apps.core.phone_numbers import InvalidPhoneNumber, normalize_booking_phone
from apps.integrations.hostaway.client import HostawayClient
from apps.integrations.hostaway.exceptions import (
    HostawayError,
    HostawayNotFoundError,
    HostawayResponseError,
)
from apps.notifications.invoice_forms import plain
from apps.notifications.services.audit import record_audit
from apps.notifications.services.invoice_search import stored_phone
from apps.properties.models import Property

from .booking_note_classification import (
    PRESERVED_STAY_FIELDS,
    current_classification,
    proposed_note,
)
from .models import HostawayPhoneCorrection, Reservation
from .stay_extensions import extension_dates_current

TICKET_SALT = "hostaway-guest-contact.v2"
SEARCH_SALT = "hostaway-guest-contact-search.v1"
MAX_ID = 2**63 - 1
PAGE_SIZE = 100
PAGES_PER_REQUEST = 4
BOOKED_STATUSES = {
    "new",
    "modified",
    "confirmed",
    "awaitingpayment",
    "pending",
    "unconfirmed",
    "awaitingguestverification",
    "cancelled",
    "canceled",
    "checkedin",
    "checkedout",
    "completed",
    "noshow",
}
ACTIVE_STATUSES = {"new", "modified", "confirmed"}
BOOKING_REFERENCES = ("id", "channelReservationId", "confirmationCode", "reservationId")
EDIT_FIELDS = {
    "phone": ("رقم جوال الضيف", 96),
    "guestFirstName": ("الاسم الأول", 50),
    "guestLastName": ("اسم العائلة", 50),
    "guestEmail": ("البريد الإلكتروني", 254),
    "guestAddress": ("العنوان", 151),
    "guestCity": ("المدينة", 64),
    "guestState": ("المنطقة", 64),
    "guestZipCode": ("الرمز البريدي", 16),
    "guestCountry": ("رمز الدولة للعنوان", 2),
}
CONTACT_FIELDS = ("guestName", "guestPhone", *EDIT_FIELDS)


class BookingLookupForm(forms.Form):
    kind = forms.ChoiceField(
        choices=(("auto", "كل الحجوزات"), ("reference", "رقم الحجز"), ("phone", "الجوال"))
    )
    query = forms.CharField(
        label="رقم الحجز أو الجوال",
        max_length=96,
        required=False,
    )
    guest_type = forms.ChoiceField(
        choices=(
            ("", "كل الضيوف"),
            ("new", "ضيف جديد"),
            ("returning", "ضيف عائد"),
            ("unknown", "بيانات غير كافية"),
        ),
        required=False,
    )

    def clean(self):
        cleaned = super().clean()
        kind, value = cleaned.get("kind"), cleaned.get("query")
        if not kind:
            return cleaned
        if not value:
            if kind != "auto":
                self.add_error("query", "أدخل رقم الحجز أو الجوال.")
            return cleaned
        if kind == "phone":
            try:
                cleaned["query"] = normalize_booking_phone(value)
            except InvalidPhoneNumber:
                self.add_error("query", "أدخل رقم جوال صالحًا للبحث.")
        else:
            value = "".join(
                str(unicodedata.decimal(char)) if char.isdecimal() else char for char in value
            )
            if kind == "auto":
                cleaned["query"] = value.removeprefix("#").strip()
                try:
                    cleaned["phone"] = normalize_booking_phone(value)
                except InvalidPhoneNumber:
                    if value.startswith(("+", "00")):
                        self.add_error("query", "أدخل رقم جوال صالحًا للبحث.")
            elif re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
                cleaned["query"] = value
            else:
                self.add_error("query", "أدخل رقم الحجز في Hostaway أو مرجعه لدى المنصة.")
        return cleaned


class ContactPhoneFields(forms.Form):
    guest_phone_country = forms.ChoiceField(
        label="دولة الجوال",
        required=False,
        initial="SA",
        widget=forms.Select(attrs={"data-phone-country": ""}),
        choices=[
            (code, f"{code} (+{phonenumbers.country_code_for_region(code)})")
            for code in ("SA", *sorted(phonenumbers.SUPPORTED_REGIONS - {"SA"}))
        ],
    )
    phone = forms.CharField(
        label="رقم جوال الضيف",
        required=False,
        max_length=96,
        help_text="أدخل الرقم مع المفتاح الدولي أو اختر دولة الجوال للرقم المحلي.",
        widget=forms.TextInput(
            attrs={
                "data-guest-phone": "",
                "type": "tel",
                "dir": "ltr",
                "autocomplete": "off",
                "placeholder": "+966",
            }
        ),
    )

    def __init__(self, reservation_id, *, phone="", required=False):
        super().__init__(auto_id=f"contact-{reservation_id}-%s")
        self.fields["phone"].required = required
        self.initial["phone"] = phone
        self.error_id = f"contact-phone-error-{reservation_id}"
        self.help_id = f"contact-phone-help-{reservation_id}"
        self.fields["phone"].widget.attrs["aria-describedby"] = f"{self.help_id} {self.error_id}"
        if phone.startswith("+"):
            try:
                region = phonenumbers.region_code_for_number(phonenumbers.parse(phone))
            except phonenumbers.NumberParseException:
                region = None
            if region in phonenumbers.SUPPORTED_REGIONS:
                self.initial["guest_phone_country"] = region


def _page_url():
    return reverse("notifications:missing_booking_phones")


def _identifier(value):
    return type(value) is int and 0 < value <= MAX_ID


def _booking_identity(row):
    status = plain(row.get("status")).casefold()
    if (
        not _identifier(row.get("id"))
        or not _identifier(row.get("listingMapId"))
        or status not in BOOKED_STATUSES
    ):
        return None
    try:
        arrival = date.fromisoformat(row["arrivalDate"])
        departure = date.fromisoformat(row["departureDate"])
    except (KeyError, ValueError, TypeError):
        return None
    if departure < arrival:
        return None
    return [
        row["id"],
        row["listingMapId"],
        row.get("channelId"),
        arrival.isoformat(),
        departure.isoformat(),
        plain(row.get("channelName")),
        plain(row.get("source")),
        plain(row.get("originalChannel")),
        str(row.get("channelReservationId") or ""),
        "confirmed" if status in ACTIVE_STATUSES else status,
    ]


def _phone(row):
    for field in ("phone", "guestPhone"):
        value = row.get(field)
        if not isinstance(value, str) or not value.strip():
            continue
        existing = stored_phone({**row, "phone": value})
        if existing:
            return existing
        try:
            return normalize_booking_phone(value)
        except InvalidPhoneNumber:
            pass
    return ""


def _known_phone_fields(row):
    return any(name in row for name in ("phone", "guestPhone")) and all(
        row.get(name) is None or isinstance(row[name], str) for name in ("phone", "guestPhone")
    )


def _digest(value):
    return salted_hmac(
        TICKET_SALT, json.dumps(value, sort_keys=True, ensure_ascii=False), algorithm="sha256"
    ).hexdigest()


def _contact_snapshot(row):
    return {key: plain(row.get(key)) for key in CONTACT_FIELDS}


def _visible_contact(row):
    return {**_contact_snapshot(row), "phone": _phone(row) or plain(row.get("phone"))}


def _ticket(request, row, mode, classification=None):
    payload = dict(
        actor=str(request.user.pk),
        id=row["id"],
        mode=mode,
        identity=_digest(_booking_identity(row)),
        snapshot=_digest(_contact_snapshot(row)),
    )
    if mode == "quick":
        payload["note"] = _digest(row.get("hostNote"))
        payload["stay"] = _digest(_protected_stay(row))
        payload["classification"] = classification
    return signing.dumps(payload, salt=TICKET_SALT)


def _read_current(client, reservation_id):
    result = client.get_paid_source_document(reservation_id)
    row = result.get("result") if isinstance(result, dict) else None
    if (
        not isinstance(row, dict)
        or result.get("status") != "success"
        or row.get("id") != reservation_id
    ):
        raise HostawayResponseError("Could not verify the reservation contact.")
    return row


def _field_value(row, field):
    if field == "hostNote":
        return row.get(field)
    return _phone(row) if field == "phone" else plain(row.get(field))


def _protected_stay(row):
    return {key: row.get(key) for key in PRESERVED_STAY_FIELDS}


def _change_digest(row, fields):
    values = [_booking_identity(row), fields]
    if "hostNote" in fields:
        values.append(_protected_stay(row))
    return _digest(values)


def _observed_digest(row, fields):
    return _change_digest(row, {key: _field_value(row, key) for key in fields})


def _matches_readback(claim, row):
    return bool(
        claim.expected_digest
        and _booking_identity(row)
        and constant_time_compare(
            _observed_digest(row, claim.changed_fields), claim.expected_digest
        )
    )


def _readback(claim, row):
    if not _matches_readback(claim, row):
        return False
    HostawayPhoneCorrection.objects.filter(
        pk=claim.pk, started_at=claim.started_at, verified_at__isnull=True
    ).update(verified_at=timezone.now())
    return True


def _proposed_changes(data, row, mode):
    original = _visible_contact(row)
    fields = ("phone",) if mode == "missing" else EDIT_FIELDS
    changes = {
        key: data[key].strip()
        for key in fields
        if key in data and data[key].strip() != original[key]
    }
    for key, value in changes.items():
        if len(value) > EDIT_FIELDS[key][1] or (
            key != "phone" and any(ord(char) < 32 for char in value)
        ):
            raise ValidationError(f"راجع حقل {EDIT_FIELDS[key][0]}.")
    if mode == "missing" and not data.get("phone", "").strip():
        raise ValidationError("أدخل رقم جوال صالحًا.")
    if "phone" in changes:
        region = data.get("guest_phone_country", "").strip().upper() or "SA"
        try:
            changes["phone"] = normalize_booking_phone(changes["phone"], default_region=region)
        except InvalidPhoneNumber:
            raise ValidationError("أدخل رقم جوال صالحًا مع رمز الدولة للأرقام الدولية.") from None
        if changes["phone"] == _phone(row):
            changes.pop("phone")
    if changes.get("guestEmail"):
        try:
            validate_email(changes["guestEmail"])
        except ValidationError:
            raise ValidationError("أدخل بريدًا إلكترونيًا صالحًا.") from None
    if changes.get("guestCountry"):
        if not re.fullmatch(r"[A-Za-z]{2}", changes["guestCountry"]):
            raise ValidationError("أدخل رمز الدولة بحرفين، مثل SA.")
        changes["guestCountry"] = changes["guestCountry"].upper()
    if {"guestFirstName", "guestLastName"} & changes.keys():
        name = " ".join(
            changes.get(key, original[key]) for key in ("guestFirstName", "guestLastName")
        ).strip()
        if not name or len(name) > 100:
            raise ValidationError("أدخل اسمًا صالحًا للضيف.")
        changes["guestName"] = name
    return changes


def _admit(request, row, changes):
    expected = _change_digest(row, changes)
    with transaction.atomic(durable=True):
        claim, created = HostawayPhoneCorrection.objects.select_for_update().get_or_create(
            hostaway_reservation_id=row["id"],
            defaults={"expected_digest": expected, "changed_fields": sorted(changes)},
        )
        if not created:
            if claim.verified_at is None and not _readback(claim, row):
                return None
            claim.started_at = timezone.now()
            claim.verified_at = None
            claim.expected_digest = expected
            claim.changed_fields = sorted(changes)
            claim.save(
                update_fields=("started_at", "verified_at", "expected_digest", "changed_fields")
            )
        record_audit(
            request=request,
            action="hostaway_guest_contact_update_started",
            object_type="hostaway_reservation",
            object_reference=str(row["id"]),
            summary="Authorized operations guest contact update.",
            metadata={"fields": sorted(changes)},
        )
    return claim


def _correct(request, client, ticket):
    reservation_id = ticket["id"]
    before = _read_current(client, reservation_id)
    identity = _booking_identity(before)
    if not identity or not constant_time_compare(_digest(identity), ticket["identity"]):
        return "changed"
    if ticket["mode"] == "missing" and (not _known_phone_fields(before) or _phone(before)):
        return "changed"
    if not constant_time_compare(_digest(_contact_snapshot(before)), ticket["snapshot"]):
        return "changed"
    changes = _proposed_changes(request.POST, before, ticket["mode"])
    if ticket["mode"] == "quick":
        proposed = proposed_note(
            request.POST, before, ticket["classification"], lambda pk: _read_current(client, pk)
        )
        if proposed is not None:
            if not settings.HOSTAWAY_QUICK_CLASSIFICATION_WRITE_ENABLED:
                return "classification_held"
            if not constant_time_compare(_digest(before.get("hostNote")), ticket["note"]):
                return "changed"
            if not constant_time_compare(_digest(_protected_stay(before)), ticket["stay"]):
                return "changed"
            changes["hostNote"] = proposed
    if not changes:
        return "unchanged"
    claim = _admit(request, before, changes)
    if claim is None:
        return "needs_review"

    admitted = HostawayPhoneCorrection.objects.filter(
        pk=claim.pk, started_at=claim.started_at, verified_at__isnull=True
    )
    try:
        current = _read_current(client, reservation_id)
    except HostawayError:
        admitted.delete()
        return "unavailable"
    if _booking_identity(current) != identity or _contact_snapshot(current) != _contact_snapshot(
        before
    ):
        admitted.delete()
        return "changed"
    if "hostNote" in changes and (
        "hostNote" not in current
        or current["hostNote"] != before["hostNote"]
        or _protected_stay(current) != _protected_stay(before)
    ):
        admitted.delete()
        return "changed"
    if not admitted.exists():
        return "changed"
    try:
        if "hostNote" in changes:
            client.write_reservation_classification(reservation_id, changes=changes)
        else:
            client.write_reservation_contact(reservation_id, changes=changes)
    except HostawayError:
        # A lost response is followed by a read, never another write.
        pass
    try:
        after = _read_current(client, reservation_id)
    except HostawayError:
        return "needs_review"
    return "saved" if _readback(claim, after) else "needs_review"


def _save(request):
    target = _page_url()
    result = "changed"
    notices = {
        "saved": "تم التحقق من حفظ بيانات الضيف في Hostaway.",
        "unchanged": "البيانات مطابقة لما هو مسجل في Hostaway.",
        "changed": "تغيّرت بيانات الحجز أو انتهت صلاحية العرض. افتح الحجز ثم راجع البيانات.",
        "needs_review": "تعذّر تأكيد حفظ سابق. راجع بيانات الحجز في Hostaway.",
        "unavailable": "تعذّر التحقق من الحجز في Hostaway. حاول فتح الحجز مرة أخرى.",
        "disabled": "حفظ بيانات الضيف غير متاح حاليًا.",
    }
    token = request.POST.get("ticket", "")
    try:
        ticket = signing.loads(token, salt=TICKET_SALT, max_age=900) if len(token) <= 1024 else {}
        if ticket.get("actor") == str(request.user.pk) and ticket["mode"] in {"edit", "missing"}:
            if ticket["mode"] == "edit":
                target = f"{target}?booking={ticket['id']}"
            if settings.HOSTAWAY_LIVE_BOOKING_ENABLED:
                with HostawayClient() as client:
                    result = _correct(request, client, ticket)
            else:
                result = "disabled"
    except signing.BadSignature:
        pass
    except HostawayError:
        result = "unavailable"
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect(target)
    if result in {"saved", "unchanged"}:
        messages.success(request, notices[result])
    else:
        messages.error(request, notices[result])
    return redirect(target)


def _matches(row, kind, needle, phone=""):
    if not _booking_identity(row):
        return False
    if kind == "missing":
        return _known_phone_fields(row) and not _phone(row)
    if kind == "phone":
        return _phone(row) == needle
    if kind == "auto" and phone and _phone(row) == phone:
        return True
    return any(
        str(row.get(key) or "").casefold() == needle.casefold() for key in BOOKING_REFERENCES
    )


def _scan(client, *, kind, needle="", phone="", after=None):
    visited = {after}
    for _ in range(PAGES_PER_REQUEST):
        page = client.guest_contact_search_page(after_id=after)
        if any(row["id"] in visited for row in page):
            raise HostawayResponseError("Reservation lookup repeated a record.")
        visited.update(row["id"] for row in page)
        matches = [row for row in page if _matches(row, kind, needle, phone)]
        next_id = page[-1]["id"] if len(page) == PAGE_SIZE else None
        if matches or next_id is None:
            return matches, next_id
        after = next_id
    return [], after


def _lookup(request, form):
    kind, needle = form.cleaned_data["kind"], form.cleaned_data["query"]
    after = None
    if continuation := request.POST.get("continuation"):
        if len(continuation) > 1024:
            raise signing.BadSignature
        data = signing.loads(continuation, salt=SEARCH_SALT, max_age=900)
        if data[:3] != [str(request.user.pk), kind, _digest(needle)] or not _identifier(data[3]):
            raise signing.BadSignature
        after = data[3]
    with HostawayClient() as client:
        if (
            after is None
            and kind != "phone"
            and not form.cleaned_data.get("phone")
            and needle.isdecimal()
            and len(needle) <= 19
        ):
            identifier = int(needle)
            if _identifier(identifier):
                try:
                    row = _read_current(client, identifier)
                except HostawayNotFoundError:
                    pass
                else:
                    if _matches(row, "reference", needle):
                        return [row], None
        return _scan(
            client, kind=kind, needle=needle, phone=form.cleaned_data.get("phone", ""), after=after
        )


def _local_search(form, *, completed=False):
    values = form.cleaned_data
    query = values["query"]
    if values["kind"] != "auto" or values.get("phone"):
        return None
    # Keep the existing name, email and website-reference search available.
    reference = re.fullmatch(r"[A-Z0-9_-]{5,80}", query.upper())
    looks_external = reference and (any(char.isdecimal() for char in query) or query.isupper())
    if (
        not completed
        and looks_external
        and not Reservation.objects.filter(public_reference__iexact=query).exists()
    ):
        return None
    params = urlencode(
        {k: v for k, v in {"q": query, "guest_type": values["guest_type"]}.items() if v}
    )
    return reverse("notifications:booking_list") + (f"?{params}" if params else "")


def _summaries(request, rows, *, missing=False):
    listings = {row["listingMapId"] for row in rows}
    properties = {}
    for prop in Property.objects.filter(
        Q(hostaway_listing_id__in=listings) | Q(hostaway_listing_map_id__in=listings)
    ):
        for listing_id in (prop.hostaway_listing_id, prop.hostaway_listing_map_id):
            properties[listing_id] = prop
    claims = HostawayPhoneCorrection.objects.in_bulk([row["id"] for row in rows])
    summaries = []
    for row in rows:
        claim = claims.get(row["id"])
        pending = bool(claim and claim.verified_at is None)
        prop = properties.get(row["listingMapId"])
        arrival, departure = (
            date.fromisoformat(row["arrivalDate"]),
            date.fromisoformat(row["departureDate"]),
        )
        can_extend = bool(
            not missing
            and prop
            and prop.is_visible
            and prop.hostaway_is_active
            and prop.hostaway_listing_map_id == row["listingMapId"]
            and plain(row.get("status")).casefold() in ACTIVE_STATUSES
            and not plain(row.get("hostNote")).startswith(("DU08:", "MorningStay "))
            and not any(
                plain(row.get(key)).casefold() in {"lsa_dayuse", "lsa_morningstay"}
                for key in ("provider", "source")
            )
            and extension_dates_current(prop, arrival, departure)
        )
        summaries.append(
            {
                "id": row["id"],
                "name": plain(row.get("guestName"))[:160],
                "property": prop,
                "listing_id": row["listingMapId"],
                "listing_name": plain(row.get("listingName"))[:160],
                "source": plain(row.get("channelName") or row.get("source"))[:80],
                "arrival": arrival,
                "departure": departure,
                "can_extend": can_extend,
                "needs_review": pending,
                "ticket": _ticket(request, row, "missing") if missing else "",
                "phone_form": ContactPhoneFields(row["id"], required=True) if missing else None,
            }
        )
    return summaries


def _edit_context(request, booking_id):
    if not re.fullmatch(r"[0-9]{1,19}", booking_id) or not _identifier(int(booking_id)):
        return None
    with HostawayClient() as client:
        row = _read_current(client, int(booking_id))
    if not _booking_identity(row):
        return None
    return _contact_editor(request, row, _summaries(request, [row])[0], "edit")


def _contact_editor(request, row, booking, mode):
    if booking["needs_review"]:
        claim = HostawayPhoneCorrection.objects.filter(
            pk=row["id"], verified_at__isnull=True
        ).first()
        if claim is None or _matches_readback(claim, row):
            booking["needs_review"] = False
    contact = _visible_contact(row)
    booking["fields"] = [
        {"key": key, "label": label, "value": contact[key], "limit": max(limit, len(contact[key]))}
        for key, (label, limit) in EDIT_FIELDS.items()
        if key != "phone"
    ]
    booking["phone_form"] = ContactPhoneFields(row["id"], phone=contact["phone"][:96])
    classification = current_classification(row) if mode == "quick" else None
    booking["classification"] = classification
    booking["ticket"] = _ticket(request, row, mode, classification)
    return booking


@transaction.non_atomic_requests
@operations_access_required
@require_http_methods(["GET", "POST"])
def missing_booking_phones(request):
    if request.method == "POST" and request.POST.get("action") == "save":
        return _save(request)

    context = {
        "writes_enabled": settings.HOSTAWAY_LIVE_BOOKING_ENABLED,
        "form": BookingLookupForm(),
        "booking_panel": "missing",
    }
    try:
        if request.method == "POST":
            form = BookingLookupForm(request.POST)
            context.update(form=form, lookup=True, booking_panel="all")
            if form.is_valid():
                if not request.POST.get("continuation") and (local := _local_search(form)):
                    return redirect(local)
                rows, after = _lookup(request, form)
                if not rows and after is None and (local := _local_search(form, completed=True)):
                    return redirect(local)
                context["bookings"] = _summaries(request, rows)
                if after is not None:
                    context["continuation"] = signing.dumps(
                        [
                            str(request.user.pk),
                            form.cleaned_data["kind"],
                            _digest(form.cleaned_data["query"]),
                            after,
                        ],
                        salt=SEARCH_SALT,
                    )
        elif "booking" in request.GET:
            context["edit"] = _edit_context(request, request.GET["booking"])
            context["not_found"] = context["edit"] is None
            if context["edit"] and settings.HOSTAWAY_LIVE_BOOKING_ENABLED:
                from .morning_billing import address_context

                context.update(address_context(request))
        else:
            cursor = request.GET.get("after", "")
            after = int(cursor) if re.fullmatch(r"[0-9]{1,19}", cursor) else None
            if cursor and not _identifier(after):
                raise signing.BadSignature
            with HostawayClient() as client:
                rows, context["next_id"] = _scan(client, kind="missing", after=after)
            context["bookings"] = _summaries(request, rows, missing=True)
    except HostawayNotFoundError:
        context["not_found"] = True
    except (HostawayError, signing.BadSignature):
        context["load_error"] = True
    return render(request, "admin/reservations/missing_booking_phones.html", context)
