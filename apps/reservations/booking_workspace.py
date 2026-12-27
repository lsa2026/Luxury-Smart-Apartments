"""Operations entry points for all Hostaway bookings and one availability form."""

from datetime import UTC, time
from time import monotonic
from urllib.parse import urlencode
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.crypto import salted_hmac
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from redis.exceptions import RedisError

from apps.accounts.access import operations_access_required
from apps.core.assisted_attribution import (
    bind_existing_booking_reference,
    can_add_booking_reference,
    existing_booking_reference_targets,
)
from apps.core.attribution_forms import ExistingBookingReferenceForm
from apps.core.attribution_models import BookingAttribution
from apps.core.booking_guest_kind import AdminGuestKind
from apps.core.templatetags.presentation import localized_property_name
from apps.integrations.hostaway.client import HostawayClient
from apps.integrations.hostaway.exceptions import (
    HostawayError,
    HostawayNotFoundError,
    HostawayResponseError,
)
from apps.notifications.invoice_forms import plain
from apps.properties.models import Property

from .booking_note_classification import EXTENSION_CHOICES, STAY_CHOICES
from .day_use_models import DayUseHostawayOwnership
from .missing_booking_phones import (
    ACTIVE_STATUSES,
    BOOKING_REFERENCES,
    PAGE_SIZE,
    TICKET_SALT,
    BookingLookupForm,
    _booking_identity,
    _contact_editor,
    _correct,
    _identifier,
    _known_phone_fields,
    _phone,
    _read_current,
    _summaries,
)
from .models import Reservation
from .morning_billing import address_context
from .morning_hostaway import KEY as MORNING_HOSTAWAY_KEY
from .morning_models import MorningStay
from .operations_forms import ManualBookingAvailabilityForm
from .services.booking_list_summary import attach_booking_list_summaries
from .services.stay_lifecycle import cancellation_blocker

PAGE_LENGTH = 24
PANELS = {
    "all": "كل الحجوزات",
    "active": "الحجوزات القائمة",
    "today": "اليوم",
    "follow": "تحتاج متابعة",
}
STATUS_LABELS = {
    "confirmed": "مؤكد",
    "pending": "قيد التأكيد",
    "ended": "انتهت الإقامة",
    "cancelled": "ملغى",
}
KIND_LABELS = {"overnight": "عادي بالليالي", "morning": "صباحي", "day": "نهاري بالساعات"}
WINDOW_SALT = "operations.booking-window.v1"
SORT_OPTIONS = {
    "created_desc": "تاريخ إنشاء الحجز · الأحدث أولًا",
    "created_asc": "تاريخ إنشاء الحجز · الأقدم أولًا",
}
SORT_TTL = 600
NAV_SALT = "operations.booking-quick-navigation.v1"
WORKSPACE_FILTERS = ("query", "view", "status", "channel", "listing", "stay_kind", "sort")
SORT_DISPLAY_FIELDS = (
    "id",
    "name",
    "listing_id",
    "listing_name",
    "source",
    "arrival",
    "departure",
    "kind",
    "kind_label",
    "status",
    "status_label",
    "service_starts_at",
    "service_ends_at",
    "missing_phone",
    "awaiting_payment",
    "paid_totals",
    "source_created_date",
)


def _mode(row):
    markers = {plain(row.get(key)).casefold() for key in ("source", "provider")}
    note = plain(row.get("hostNote"))
    if "lsa_dayuse" in markers or note.startswith("DU08:"):
        return "day"
    if "lsa_morningstay" in markers or note.startswith("MorningStay "):
        return "morning"
    return "overnight"


def _source_matches(row, needle, phone):
    if not needle:
        return True
    if any(str(row.get(key) or "").casefold() == needle for key in BOOKING_REFERENCES):
        return True
    if phone:
        return _phone(row) == phone
    return any(
        needle in plain(row.get(key)).casefold()
        for key in ("guestName", "guestFirstName", "guestLastName", "guestEmail")
    )


def _status(row, departure, today):
    raw = plain(row.get("status")).casefold()
    if raw in {"cancelled", "canceled", "noshow"}:
        return "cancelled"
    if raw in {"checkedout", "completed"} or departure < today:
        return "ended"
    return "confirmed" if raw in ACTIVE_STATUSES | {"checkedin"} else "pending"


def _today(property_obj):
    name = property_obj.time_zone_name
    if not name:
        name = "Africa/Casablanca" if property_obj.country_code == "MA" else "Asia/Riyadh"
    try:
        return timezone.localdate(timezone=ZoneInfo(name))
    except ZoneInfoNotFoundError:
        return timezone.localdate()


def _decorate(request, rows):
    items = _summaries(request, rows)
    local = {
        booking.hostaway_reservation_id: booking
        for booking in Reservation.objects.filter(
            hostaway_reservation_id__in=[row["id"] for row in rows],
            is_test=False,
        ).select_related("booking_intent", "property")
    }
    attach_booking_list_summaries(list(local.values()))
    modes = {row["id"]: _mode(row) for row in rows}
    morning_ids = [key for key, mode in modes.items() if mode == "morning"]
    day_ids = [key for key, mode in modes.items() if mode == "day"]
    morning_reservation_lookup = (
        f"availability_evidence__{MORNING_HOSTAWAY_KEY}__reservation_id__in"
    )
    morning_links = (
        {
            stay.availability_evidence[MORNING_HOSTAWAY_KEY]["reservation_id"]: stay
            for stay in MorningStay.objects.filter(**{morning_reservation_lookup: morning_ids})
        }
        if morning_ids
        else {}
    )
    day_links = {
        link.provider_reservation_id: link.stay
        for link in DayUseHostawayOwnership.objects.filter(
            provider_reservation_id__in=day_ids
        ).select_related("stay")
    }
    for row, item in zip(rows, items, strict=True):
        today = _today(item["property"]) if item["property"] else timezone.localdate()
        item["status"] = _status(row, item["departure"], today)
        item["status_label"] = STATUS_LABELS[item["status"]]
        item["kind"] = modes[item["id"]]
        item["kind_label"] = KIND_LABELS[item["kind"]]
        service = morning_links.get(item["id"]) or day_links.get(item["id"])
        arrival, departure = item["arrival"], item["departure"]
        if service and item["property"] and service.property_id == item["property"].pk:
            route = (
                "notifications:morning_detail"
                if item["kind"] == "morning"
                else "notifications:day_use_detail"
            )
            item["local_url"] = reverse(route, args=[service.pk])
            source_zone = ZoneInfo(service.time_zone)
            start = service.starts_at.astimezone(source_zone)
            end = service.ends_at.astimezone(source_zone)
            item["service_starts_at"] = start.replace(tzinfo=None)
            item["service_ends_at"] = end.replace(tzinfo=None)
            arrival, departure = start.date(), end.date()
            item["status"] = _status(row, departure, today)
            item["status_label"] = STATUS_LABELS[item["status"]]
            if item["kind"] == "morning" and item["status"] == "confirmed":
                item["cancel_url"] = item["local_url"]
        item["missing_phone"] = _known_phone_fields(row) and not _phone(row)
        booking = local.get(item["id"])
        item["paid_totals"] = booking.admin_paid_totals if booking else ()
        item["awaiting_payment"] = plain(row.get("paymentStatus")).casefold() in {
            "unpaid",
            "not_paid",
            "pending",
            "awaitingpayment",
        } or bool(
            booking
            and not item["paid_totals"]
            and (booking.payment_status or "").casefold() in {"unpaid", "not_paid", "pending"}
        )
        item["active"] = item["status"] == "confirmed"
        item["today"] = (
            item["status"] not in {"cancelled", "ended"} and arrival <= today <= departure
        )
        item["follow"] = item["status"] not in {"cancelled", "ended"} and (
            item["missing_phone"] or item["awaiting_payment"]
        )
        if booking:
            item["local_url"] = reverse("notifications:booking_detail", args=[booking.pk])
            item["can_cancel"] = (
                settings.BOOKING_CANCELLATION_REQUEST_ENABLED
                and item["status"] == "confirmed"
                and booking.source_type == Reservation.SourceType.DIRECT_WEBSITE
                and booking.booking_intent_id
                and not cancellation_blocker(booking)
            )
    return items


class WorkspaceFilters(BookingLookupForm):
    kind = forms.ChoiceField(choices=(("auto", "كل الحجوزات"),), required=False, initial="auto")
    view = forms.ChoiceField(choices=tuple(PANELS.items()), required=False)
    status = forms.ChoiceField(choices=[("", "كل الحالات"), *STATUS_LABELS.items()], required=False)
    channel = forms.CharField(label="القناة", required=False, max_length=80)
    listing = forms.IntegerField(required=False, min_value=1)
    stay_kind = forms.ChoiceField(
        choices=[("", "كل أنواع الحجز"), *KIND_LABELS.items()], required=False
    )
    sort = forms.ChoiceField(
        label="الترتيب", choices=[("", "الترتيب الافتراضي"), *SORT_OPTIONS.items()], required=False
    )


def _filter_identity(values):
    values_in_order = tuple(
        values.get(key) or ""
        for key in ("query", "view", "status", "channel", "listing", "stay_kind")
    )
    if values.get("sort"):
        values_in_order += (values["sort"],)
    return salted_hmac(WINDOW_SALT, repr(values_in_order), algorithm="sha256").hexdigest()


def _matching_items(request, page, values):
    query = (values.get("query") or "").casefold()
    rows = [
        row
        for row in page
        if _booking_identity(row)
        and (not values["listing"] or row["listingMapId"] == values["listing"])
        and _source_matches(row, query, values.get("phone"))
    ]
    for item in _decorate(request, rows):
        if (
            (values["view"] == "all" or item[values["view"]])
            and (not values["status"] or values["status"] == item["status"])
            and (not values["stay_kind"] or values["stay_kind"] == item["kind"])
            and (not values["channel"] or values["channel"].casefold() in item["source"].casefold())
        ):
            yield item


def _list_page(client, request, values, after):
    matches = []
    visited = {after}
    for _ in range(3):
        page = client.guest_contact_search_page(after_id=after)
        if any(row["id"] in visited for row in page):
            raise HostawayResponseError("Reservation lookup repeated a record.")
        visited.update(row["id"] for row in page)
        for item in _matching_items(request, page, values):
            matches.append(item)
            if len(matches) == PAGE_LENGTH:
                last = (
                    None if len(page) < PAGE_SIZE and item["id"] == page[-1]["id"] else item["id"]
                )
                return matches, last
        if len(page) < PAGE_SIZE:
            return matches, None
        after = page[-1]["id"]
        if matches:
            break
    return matches, after


def _source_created_at(row):
    value = row.get("reservationDate")
    if not isinstance(value, str):
        return None
    try:
        stamp = parse_datetime(value.strip())
        if stamp is None:
            return None
        return (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _created_order(request, values):
    dated, undated = [], []
    after, visited = None, set()
    deadline = monotonic() + 40
    with HostawayClient(timeout=7, max_get_attempts=1) as client:
        while True:
            if monotonic() >= deadline:
                raise HostawayResponseError("Booking creation-date scan did not complete.")
            page = client.guest_contact_search_page(after_id=after)
            if not page:
                break
            dates = {row["id"]: _source_created_at(row) for row in page}
            if visited.intersection(dates):
                raise HostawayResponseError("Reservation lookup repeated a record.")
            visited.update(dates)
            for item in _matching_items(request, page, values):
                booking_id = item["id"]
                stamp = dates[booking_id]
                item["source_created_date"] = stamp.date() if stamp else None
                row = {field: item.get(field) for field in SORT_DISPLAY_FIELDS}
                if item["property"]:
                    row["property_name"] = localized_property_name(item["property"])
                if stamp:
                    dated.append((stamp, booking_id, row))
                else:
                    undated.append((booking_id, row))
            after = page[-1]["id"]
    dated.sort(key=lambda item: item[:2], reverse=values["sort"] == "created_desc")
    undated.sort(key=lambda item: item[0], reverse=True)
    return [row for _, _, row in dated] + [row for _, row in undated]


def _sort_cache_key(identity, key):
    return f"booking-sort:{identity[0]}:{identity[1]}:{key}"


def _sorted_page(request, values, identity, cursor):
    # Cache only the rendered list fields. Raw provider rows and contact details
    # are never part of the snapshot or the signed page cursor.
    if cursor is None:
        key, offset = uuid4().hex, 0
        rows = _created_order(request, values)
    else:
        key, offset = cursor
        if (
            not isinstance(key, str)
            or len(key) != 32
            or not _identifier(offset)
            or offset % PAGE_LENGTH
        ):
            raise signing.BadSignature
    cache_key = _sort_cache_key(identity, key)
    if cursor is not None:
        rows = cache.get(cache_key)
        if rows is None or offset >= len(rows):
            raise signing.BadSignature
    end = offset + PAGE_LENGTH
    more = end < len(rows)
    if cursor is None and rows:
        cache.set(cache_key, rows, SORT_TTL)
    navigation = signing.dumps([identity, key, values["sort"]], salt=NAV_SALT) if rows else ""
    return rows[offset:end], [key, end] if more else None, navigation


def _navigation_links(rows, booking_id, token, direction):
    ids = [item["id"] for item in rows]
    index = ids.index(booking_id)

    def link(target):
        return (
            reverse("notifications:channel_booking_detail", args=[target])
            + "?"
            + urlencode({"window": token})
        )

    return {
        "sort_label": SORT_OPTIONS[direction],
        "current_url": link(booking_id),
        "previous_url": link(ids[index - 1]) if index else "",
        "next_url": link(ids[index + 1]) if index + 1 < len(ids) else "",
    }


def _quick_navigation(request, booking_id):
    token = request.GET.get("window", "")
    if not token or len(token) > 512:
        return {}
    try:
        identity, key, direction = signing.loads(token, salt=NAV_SALT, max_age=SORT_TTL)
        if identity[0] != str(request.user.pk) or direction not in SORT_OPTIONS:
            return {}
        rows = cache.get(_sort_cache_key(identity, key)) or []
        return _navigation_links(rows, booking_id, token, direction)
    except (signing.BadSignature, RedisError, ValueError, TypeError, IndexError):
        return {}


def _start_quick_navigation(request, booking_id):
    data = {key: request.POST.get(key, "") for key in WORKSPACE_FILTERS}
    form = WorkspaceFilters({**data, "kind": "auto", "sort": data["sort"] or "created_desc"})
    if not form.is_valid():
        return JsonResponse({"notice": "تعذّر قراءة فلاتر البحث."}, status=400)
    values = form.cleaned_data
    identity = [str(request.user.pk), _filter_identity(values)]
    direction = values["sort"]
    key = uuid4().hex
    token = signing.dumps([identity, key, direction], salt=NAV_SALT)
    try:
        rows = _created_order(request, {**values, "view": values["view"] or "all"})
        links = _navigation_links(rows, booking_id, token, direction)
        cache.set(_sort_cache_key(identity, key), rows, SORT_TTL)
    except ValueError:
        return JsonResponse({"notice": "الحجز لم يعد ضمن النتائج المطابقة. أعد البحث."}, status=409)
    except (HostawayError, RedisError):
        return JsonResponse(
            {"notice": "تعذّر تحميل ترتيب الحجوزات من Hostaway. حاول مرة أخرى."},
            status=503,
        )
    return JsonResponse(links)


@operations_access_required
@never_cache
@translation.override("ar")
@require_http_methods(["GET", "POST"])
def workspace(request):
    data = dict((request.POST if request.method == "POST" else request.GET).items())
    data["kind"] = "auto"
    form = WorkspaceFilters(data)
    context = {
        "title": "إدارة الحجوزات",
        "form": form,
        "panels": PANELS,
        "loyalty_ui_enabled": settings.LOYALTY_ENABLED and settings.LOYALTY_UI_ENABLED,
    }
    context["properties"] = (
        Property.objects.filter(hostaway_listing_map_id__isnull=False)
        .order_by("city_ar", "name_ar")
        .values("name_ar", "hostaway_listing_map_id")
    )
    if form.is_valid():
        values = form.cleaned_data
        requested_view = values["view"] or "all"
        context.update(active_view=requested_view, filters=values)
        context["navigation_filters"] = {key: values[key] for key in WORKSPACE_FILTERS}
        current_identity = [str(request.user.pk), _filter_identity(values)]
        try:
            cursor = data.get("cursor")
            after = None
            if cursor:
                identity, after = signing.loads(
                    cursor, salt=WINDOW_SALT, max_age=SORT_TTL if values["sort"] else 1800
                )
                if identity != current_identity or (not values["sort"] and not _identifier(after)):
                    raise signing.BadSignature
            selection = {**values, "view": requested_view}
            if values["sort"]:
                items, next_id, navigation = _sorted_page(
                    request, selection, current_identity, after
                )
                context["navigation"] = navigation
            else:
                with HostawayClient() as client:
                    items, next_id = _list_page(client, request, selection, after)
            context["bookings"] = items
            if next_id:
                context["cursor"] = signing.dumps(
                    [current_identity, next_id],
                    salt=WINDOW_SALT,
                )
        except (HostawayError, signing.BadSignature, RedisError, TypeError, ValueError):
            context["load_error"] = True
    return render(request, "admin/reservations/channel_booking_workspace.html", context)


def _quick_save(request, booking_id):
    status = "changed"
    notices = {
        "saved": "تم التحقق من الحفظ في Hostaway.",
        "unchanged": "لا توجد تغييرات للحفظ.",
        "changed": "تغيّر الحجز أو انتهت صلاحية التحرير. أعد فتحه وراجع القيم.",
        "needs_review": "تعذّر تأكيد التحديث. راجع الحجز قبل إعادة المحاولة.",
        "unavailable": "تعذّر قراءة الحجز من Hostaway.",
        "disabled": "الحفظ غير متاح حاليًا.",
        "classification_held": "حفظ التصنيفات معلّق حتى التحقق من عدم تشغيل رسائل الضيوف.",
    }
    token = request.POST.get("ticket", "")
    try:
        if len(token) <= 1800:
            ticket = signing.loads(token, salt=TICKET_SALT, max_age=900)
            if (ticket.get("actor"), ticket.get("id"), ticket.get("mode")) == (
                str(request.user.pk),
                booking_id,
                "quick",
            ):
                if settings.HOSTAWAY_LIVE_BOOKING_ENABLED:
                    with HostawayClient() as client:
                        status = _correct(request, client, ticket)
                else:
                    status = "disabled"
    except signing.BadSignature:
        pass
    except HostawayError:
        status = "unavailable"
    except ValidationError as error:
        status = "invalid"
        notices[status] = error.messages[0]
    success = status in {"saved", "unchanged"}
    if request.headers.get("Accept") == "application/json":
        return JsonResponse(
            {"saved": success, "notice": notices[status]}, status=200 if success else 409
        )
    (messages.success if success else messages.error)(request, notices[status])
    return redirect(request.get_full_path())


def _save_booking_reference(request, booking_id):
    form = ExistingBookingReferenceForm(request.POST)
    success = False
    notice = "أدخل مرجع الاستفسار من رسالة واتساب."
    if form.is_valid():
        try:
            bind_existing_booking_reference(
                booking_id, code=form.cleaned_data["attribution_reference"], actor=request.user
            )
        except ValidationError as error:
            notice = error.messages[0]
        else:
            success = True
            notice = "تم ربط الحجز بمرجع الاستفسار من واتساب."
    if request.headers.get("Accept") == "application/json":
        return JsonResponse({"saved": success, "notice": notice}, status=200 if success else 409)
    (messages.success if success else messages.error)(request, notice)
    return redirect(request.get_full_path())


@transaction.non_atomic_requests
@operations_access_required
@never_cache
@sensitive_post_parameters("attribution_reference")
@translation.override("ar")
@require_http_methods(["GET", "POST"])
def workspace_detail(request, booking_id):
    if not _identifier(booking_id):
        raise Http404
    if request.method == "POST":
        if request.POST.get("action") == "navigation":
            return _start_quick_navigation(request, booking_id)
        if request.POST.get("action") == "link_inquiry_reference":
            return _save_booking_reference(request, booking_id)
        return _quick_save(request, booking_id)
    try:
        with HostawayClient() as client:
            row = _read_current(client, booking_id)
        if not _booking_identity(row):
            raise Http404
        booking = _contact_editor(request, row, _decorate(request, [row])[0], "quick")
        booking["source_created_date"] = (
            created.date() if (created := _source_created_at(row)) else None
        )
    except HostawayNotFoundError as exc:
        raise Http404 from exc
    except HostawayError:
        return render(
            request,
            "admin/reservations/channel_booking_detail.html",
            {"title": "إدارة الحجز", "load_error": True},
            status=503,
        )
    navigation = _quick_navigation(request, booking_id)
    attribution_form = None
    attribution_summary = None
    quote_id = (
        existing_booking_reference_targets()
        .filter(hostaway_reservation_id=booking_id)
        .values_list("booking_intent__quote_id", flat=True)
        .first()
    )
    if quote_id:
        attribution = BookingAttribution.objects.filter(quote_id=quote_id).first()
        if can_add_booking_reference(attribution):
            attribution_form = ExistingBookingReferenceForm()
        else:
            attribution_summary = attribution.summary
    return render(
        request,
        "admin/reservations/channel_booking_detail.html",
        {
            "title": "إدارة الحجز",
            "booking": booking,
            "editor_url": request.get_full_path(),
            "navigation": navigation,
            "attribution_form": attribution_form,
            "attribution_summary": attribution_summary,
            "guest_kind_choices": AdminGuestKind.choices,
            "stay_type_choices": STAY_CHOICES,
            "extension_type_choices": EXTENSION_CHOICES,
            "writes_enabled": settings.HOSTAWAY_LIVE_BOOKING_ENABLED,
            "classification_writes_enabled": settings.HOSTAWAY_QUICK_CLASSIFICATION_WRITE_ENABLED,
            **address_context(request),
        },
    )


def duration_kind(check_in, check_out, end_time):
    if check_out > check_in:
        return "overnight"
    return "morning" if end_time <= time(12) else "day"


class UnifiedBookingForm(ManualBookingAvailabilityForm):
    check_in = forms.DateField(label="تاريخ الدخول", widget=forms.DateInput(attrs={"type": "date"}))
    check_out = forms.DateField(
        label="تاريخ الخروج", widget=forms.DateInput(attrs={"type": "date"})
    )
    start_time = forms.TimeField(
        label="وقت الدخول",
        required=False,
        initial=time(9),
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
    )
    end_time = forms.TimeField(
        label="وقت الخروج",
        required=False,
        initial=time(12),
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["property"].required = False
        self.fields["property"].empty_label = "اختيار الشقة بعد فحص التوفر"
        for key in ("check_in", "check_out"):
            self.fields[key].widget.attrs.pop("min", None)

    def clean(self):
        values = forms.Form.clean(self)
        check_in = values.get("check_in")
        check_out = values.get("check_out")
        start_time = values.get("start_time")
        end_time = values.get("end_time")
        if check_in is None or check_out is None:
            return values
        property_obj = values.get("property")
        today = _today(property_obj) if property_obj else timezone.localdate()
        if check_in < today:
            self.add_error("check_in", "تاريخ الدخول مضى. لا يمكن إنشاء حجز جديد بأثر رجعي.")
        if (
            property_obj
            and property_obj.person_capacity
            and values.get("guests", 1) > property_obj.person_capacity
        ):
            self.add_error("guests", "عدد الضيوف يتجاوز سعة الشقة.")
        if check_out < check_in:
            self.add_error("check_out", "يجب أن يكون الخروج بعد الدخول.")
            return values
        if check_out == check_in:
            if start_time is None:
                self.add_error("start_time", "اختر وقت الدخول للحجز بالساعات.")
            if end_time is None:
                self.add_error("end_time", "اختر وقت الخروج للحجز بالساعات.")
            if start_time is None or end_time is None:
                return values
            if end_time <= start_time:
                self.add_error("end_time", "يجب أن يكون وقت الخروج بعد وقت الدخول.")
                return values
        mode = duration_kind(check_in, check_out, end_time)
        if mode == "morning" and start_time == time.min:
            self.add_error("start_time", "اختر دخولًا بعد منتصف الليل.")
        if mode == "day" and not settings.DAY_USE08_ENABLED:
            self.add_error(None, "الحجز النهاري غير متاح حاليًا.")
        values["mode"] = mode
        return values


@operations_access_required
@never_cache
@translation.override("ar")
@require_http_methods(["GET", "POST"])
def create(request):
    form = UnifiedBookingForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        mode = values["mode"]
        values_for_next = {"guests": values["guests"]}
        if values["property"]:
            values_for_next["property"] = values["property"].pk
        if mode == "overnight":
            route = "notifications:manual_booking_create"
            values_for_next.update(check_in=values["check_in"], check_out=values["check_out"])
        else:
            route = (
                "notifications:morning_create"
                if mode == "morning"
                else "notifications:day_use_create"
            )
            values_for_next.update(
                date=values["check_in"],
                start_time=values["start_time"].isoformat(timespec="minutes"),
                end_time=values["end_time"].isoformat(timespec="minutes"),
            )
        return redirect(reverse(route) + "?" + urlencode(values_for_next))
    return render(
        request,
        "admin/reservations/unified_booking_create.html",
        {"title": "إنشاء حجز", "form": form, "kind_labels": KIND_LABELS},
    )


def seed_availability(form, query, fields):
    """Carry only validated, non-contact initial values into the existing form."""
    for name in ("property", "guests", *fields):
        if name in query:
            try:
                cleaned = form.fields[name].clean(query[name])
            except forms.ValidationError:
                continue
            form.initial[name] = (
                cleaned.isoformat(timespec="minutes")
                if isinstance(cleaned, time)
                else cleaned.isoformat()
                if hasattr(cleaned, "isoformat")
                else cleaned
            )
