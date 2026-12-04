"""Current booking authority for explicit manual copies; never a payment/send writer."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from apps.integrations.hostaway.client import HostawayClient
from apps.integrations.hostaway.reservation_validators import (
    normalize_hostaway_reservation_status,
    validate_reservation_response,
)
from apps.notifications.invoice_admin_source import action_authority, current_actor
from apps.notifications.invoice_forms import plain
from apps.notifications.models import ManualGuestMessage
from apps.notifications.services.invoice_search import stored_phone
from apps.properties.models import Property
from apps.reservations.website_template_selector_v2 import digest2

VERSION = "site01-admin-guest-message-1"
SALT = "site01.manual-guest-message.read.v1"
LANGUAGES = (("ar", "العربية"), ("en", "English"), ("fr", "Français"))
PURPOSES = {
    "booking_confirmation": "تأكيد الحجز",
    "booking_change": "تحديث بيانات الحجز",
    "house_rules": "تعليمات المنزل",
    "checkin_guide": "دليل الوصول والدخول",
    "checkin_reminder": "تذكير الدخول",
    "checkout_reminder": "تذكير الخروج",
    "payment_link": "رابط الدفع الحالي",
    "payment_confirmation": "تأكيد الدفع المثبت",
    "booking_cancellation": "تأكيد إلغاء الحجز",
    "loyalty_invitation": "دعوة برنامج الولاء",
    "review_request": "طلب التقييم",
    "review_reminder_2": "تذكير التقييم الثاني",
    "review_reminder_3": "تذكير التقييم الثالث",
}
STATES = {
    "draft": "مسودة",
    "previewing": "جارٍ التجهيز",
    "ready": "جاهزة للمعاينة والإرسال",
    "pending": "بانتظار الناقل",
    "forwarding": "جارٍ تثبيت طلب الإرسال",
    "queued": "بانتظار الإرسال",
    "uploading": "جارٍ تجهيز المرفق للإرسال",
    "sending": "جارٍ الإرسال",
    "accepted": "قبلتها منصة الإرسال؛ لم يثبت التسليم بعد",
    "sent": "أُرسلت",
    "delivered": "تم التسليم",
    "read": "قُرئت",
    "failed": "تعذّر الإرسال",
    "rejected": "رُفض الإرسال",
    "unknown": "النتيجة غير محسومة — راجع سجل الإرسال",
    "expired": "انتهت صلاحية المعاينة",
    "cancelled": "أُوقفت",
}


def iso(value):
    return value.isoformat()


def booking_snapshot(
    hostaway_id,
    *,
    language=None,
    client=None,
    details=False,
    require_phone=True,
    capture_contact=False,
):
    client = client or HostawayClient()
    payload = client.get_reservation_invoice_data(hostaway_id)
    booking = validate_reservation_response(payload)
    if booking.reservation_id != hostaway_id:
        raise ValidationError("تعذّر مطابقة هوية الحجز.")
    raw = payload["result"]
    properties = list(
        Property.objects.filter(
            Q(hostaway_listing_map_id=booking.listing_map_id)
            | Q(hostaway_listing_id=booking.listing_map_id)
        )[:2]
    )
    if len(properties) != 1:
        raise ValidationError("الشقة غير مرتبطة بعقار معروف؛ راجع ربط الحجز أولًا.")
    prop = properties[0]
    phone = stored_phone(raw)
    if not phone and require_phone:
        raise ValidationError("لا يوجد رقم جوال دولي صالح في الحجز؛ حدّثه من إدارة الحجز.")
    zone = prop.time_zone_name
    if not zone:
        raise ValidationError("المنطقة الزمنية للشقة غير محددة.")
    from apps.reservations.models import Reservation

    local = Reservation.objects.filter(hostaway_reservation_id=hostaway_id).first()
    locale = raw.get("guestLocale") or (
        local.booking_intent.language if local and local.booking_intent_id else ""
    )
    platform = plain(raw.get("channelName") or raw.get("source")) or "Direct"
    reference = str(booking.reservation_id)
    in_hour = prop.display_check_in_hour
    if in_hour is None:
        in_hour = prop.check_in_time_start
    out_hour = prop.display_check_out_hour
    if out_hour is None:
        out_hour = prop.check_out_time
    from apps.reservations.day_use_models import DayUseStay
    from apps.reservations.morning_models import MorningStay

    short = []
    for model, source, key in (
        (MorningStay, "07", "hostaway_morning"),
        (DayUseStay, "08", "hostaway_day_use"),
    ):
        query = {f"availability_evidence__{key}__reservation_id": hostaway_id}
        for stay in model.objects.filter(**query)[:2]:
            if stay.availability_evidence[key].get("state") not in {"confirmed", "cancelled"}:
                raise ValidationError("لم يُحسم إنشاء الإقامة في المصدر.")
            short.append((stay, source))
    if len(short) > 1:
        raise ValidationError("تعددت هوية الإقامة المرتبطة بالحجز؛ يلزم مراجعة المصدر.")
    arrival, departure = booking.check_in.isoformat(), booking.check_out.isoformat()
    source = "hostaway"
    if short:
        stay, source = short[0]
        locale = locale or stay.guest_language
        if stay.property_id != prop.pk:
            raise ValidationError("تغيّر عقار الإقامة؛ أعد فتح الحجز.")
        start, end = (
            local_at(stay.starts_at, stay.time_zone),
            local_at(stay.ends_at, stay.time_zone),
        )
        inventory_start = (
            stay.inventory_arrival_date if source == "08" else start.date() - timedelta(days=1)
        )
        inventory_end = stay.inventory_departure_date if source == "08" else start.date()
        if booking.check_in != inventory_start or booking.check_out != inventory_end:
            raise ValidationError("تغيّرت مواعيد حجز الإقامة القصيرة؛ راجع ربطها قبل الإرسال.")
        arrival, departure = start.date().isoformat(), end.date().isoformat()
        check_in, check_out, zone = start.strftime("%H:%M"), end.strftime("%H:%M"), stay.time_zone
    else:
        if in_hour is None or out_hour is None or max(in_hour, out_hour) > 23:
            raise ValidationError("أوقات الدخول والخروج غير مكتملة في بيانات الشقة.")
        check_in, check_out = f"{in_hour:02d}:00", f"{out_hour:02d}:00"
    from .manual_guest_presentation import guest_language, platform_label

    locale, locale_label = guest_language(locale)
    language = language or (locale if locale in dict(LANGUAGES) else "ar")
    if language not in dict(LANGUAGES):
        raise ValidationError("اختر لغة من اللغات المعتمدة للقوالب.")
    name = plain(
        raw.get("guestName")
        or " ".join(
            filter(
                None,
                (
                    plain(raw.get("guestFirstName")),
                    plain(raw.get("guestLastName")),
                ),
            )
        )
    )
    listing = plain(getattr(prop, "name_" + language) or prop.name_en)
    if not name or not listing:
        raise ValidationError("اسم الضيف أو الشقة غير مكتمل في بيانات الحجز.")
    value = {
        "hostaway_reservation_id": hostaway_id,
        "listing_id": booking.listing_map_id,
        "property_slug": prop.slug,
        "source": source,
        "status": normalize_hostaway_reservation_status(booking.status),
        "language": language,
        "recipient_e164": phone,
        "values": {
            "guest_name": name,
            "booking_reference": reference,
            "listing_name": listing,
            "arrival_date": arrival,
            "departure_date": departure,
            "check_in_time": check_in,
            "check_out_time": check_out,
            "timezone": zone,
            "timezone_display": zone,
            "booking_platform": platform,
        },
    }
    if capture_contact:
        value["booking_email_sha256"] = digest_phone(plain(raw.get("guestEmail")).casefold())
    if details:
        value.update(
            guest_email=plain(raw.get("guestEmail")),
            guest_language_code=locale,
            guest_language_label=locale_label,
            platform_label=platform_label(platform),
        )
    return value


def financial_snapshot(snapshot, purpose):
    """Reuse real financial resource guards, excluding automated-delivery history."""
    if purpose not in {"payment_link", "payment_confirmation"}:
        return {}
    if snapshot["source"] in {"07", "08"}:
        return short_financial_snapshot(snapshot, purpose)
    from apps.payments.hyperpay.exceptions import HyperPayError
    from apps.payments.models import ReservationPaymentRequest
    from apps.payments.payment_request_source import _basis
    from apps.reservations.models import Reservation

    local = (
        Reservation.objects.filter(hostaway_reservation_id=snapshot["hostaway_reservation_id"])
        .select_related("property", "booking_intent")
        .first()
    )
    if local:
        kind = "link" if purpose == "payment_link" else "receipt"
        with transaction.atomic():
            requests = list(
                ReservationPaymentRequest.objects.select_for_update()
                .filter(
                    reservation=local,
                    status="open" if kind == "link" else "paid",
                    superseded_by__isnull=True,
                )
                .order_by("-created_at")[:21]
            )
            if not requests or len(requests) > 20:
                raise ValidationError("لا يوجد طلب دفع حالي وحيد مثبت لهذا الحجز.")
            eligible = []
            for resource in requests:
                try:
                    eligible.append(_basis(None, resource, local, manual_kind=kind))
                except (ValueError, HyperPayError):
                    continue
            if len(eligible) != 1:
                raise ValidationError("تعذّر تحديد مورد دفع حالي وحيد؛ راجع صفحة الدفع.")
            binding, phone, values = eligible[0]
            if (
                phone != snapshot["recipient_e164"]
                or binding["arrival_date"] != snapshot["values"]["arrival_date"]
                or binding["departure_date"] != snapshot["values"]["departure_date"]
            ):
                raise ValidationError("بيانات طلب الدفع تختلف عن الحجز الحالي؛ راجع طلب الدفع.")
            return {"binding": binding, "values": values}
    raise ValidationError("لا يوجد إثبات أو رابط دفع صادر من الموقع لهذا الحجز؛ لم يُنشأ رابط جديد.")


def short_financial_snapshot(snapshot, purpose):
    from django.conf import settings

    from apps.core.phone_numbers import normalize_phone_number

    if snapshot["source"] == "07":
        from apps.payments.morning_payments import public_url
        from apps.reservations import morning07_payments as proof
        from apps.reservations import morning_stays as domain
        from apps.reservations.morning_models import MorningStay as model

        key = "hostaway_morning"
    else:
        from apps.payments.day_use_payments import public_url
        from apps.reservations import day_use08_payments as proof
        from apps.reservations import day_use_stays as domain
        from apps.reservations.day_use_models import DayUseStay as model

        key = "hostaway_day_use"
    stay = model.objects.select_related("property").get(
        **{f"availability_evidence__{key}__reservation_id": snapshot["hostaway_reservation_id"]}
    )
    if (
        stay.environment != "production"
        or settings.HYPERPAY_ENVIRONMENT != "production"
        or normalize_phone_number(stay.guest_phone) != snapshot["recipient_e164"]
        or stay.status in {"review", "processing", "cancelled"}
    ):
        raise ValidationError("بيانات الدفع والإقامة الحالية تحتاج مراجعة.")
    values = {"amount": f"{stay.amount_sar:.2f}", "currency": "SAR"}
    if purpose == "payment_confirmation":
        evidence = proof.verified_facts(stay, allow_ended=True)
        if not evidence:
            raise ValidationError("لم يثبت تحصيل هذه الإقامة أو ما زال يحتاج مراجعة.")
    else:
        if (
            not settings.HYPERPAY_ENABLED
            or stay.status not in {"open", "expired"}
            or stay.paid_at
            or stay.attempts.filter(
                status__in={
                    "created",
                    "pending",
                    "unknown",
                    "review",
                    "succeeded",
                    "refunded",
                    "partially_refunded",
                }
            ).exists()
            or domain.local_inflight_conflict(stay.property, stay.starts_at, stay.ends_at)
            or domain.active_stays(
                stay.property, stay.starts_at, stay.ends_at, exclude=stay.pk
            ).exists()
        ):
            raise ValidationError("رابط الدفع غير مؤهل حاليًا؛ لم يُنشأ رابط بديل.")
        domain.verify_window(
            stay.property,
            stay.starts_at,
            stay.ends_at,
            guests=stay.guests,
            allow_started=True,
            allow_elapsed=True,
            linked_stay=stay,
        )
        values["payment_url"] = public_url(stay)
        evidence = {
            "id": str(stay.pk),
            "amount": values["amount"],
            "currency": "SAR",
            "status": stay.status,
            "environment": stay.environment,
            "starts_at": iso(stay.starts_at),
            "ends_at": iso(stay.ends_at),
        }
    return {"binding": evidence, "values": values}


def current_snapshot(
    hostaway_id, language, purpose, *, client=None, require_phone=True, capture_contact=False
):
    value = booking_snapshot(
        hostaway_id,
        language=language,
        client=client,
        require_phone=require_phone,
        capture_contact=capture_contact,
    )
    status = value["status"]
    if purpose == "booking_cancellation":
        if status != "cancelled":
            raise ValidationError("لم يُثبت إلغاء الحجز في المصدر الحالي.")
    elif status not in {"confirmed", "modified", "awaiting_payment"}:
        raise ValidationError("حالة الحجز الحالية لا تثبت إقامة قائمة لهذا النوع من الرسائل.")
    try:
        value["financial"] = financial_snapshot(value, purpose)
    except ValueError as exc:
        raise ValidationError("تعذّر التحقق من مورد الدفع الحالي؛ راجع صفحة الدفع.") from exc
    if value["financial"]:
        name, listing = value["values"]["guest_name"], value["values"]["listing_name"]
        value["values"].update(value["financial"]["values"])
        value["values"].update(guest_name=name, listing_name=listing)
    if purpose == "loyalty_invitation":
        value["values"]["loyalty_url"] = "https://luxurysmartapartments.com/my-bookings/rewards/"
    return value


def local_at(value, zone):
    # Match the existing source timezone adapter, preserving the IANA identity.
    if zone == "Africa/Casablanca" and value >= datetime(2026, 9, 20, 1, tzinfo=UTC):
        return value.astimezone(UTC)
    return value.astimezone(ZoneInfo(zone))


def create(request, hostaway_id, language, purpose, *, client=None, note="", destination=None):
    if purpose not in PURPOSES or language not in dict(LANGUAGES):
        raise ValidationError("اختر نوع رسالة ولغة معتمدين.")
    auth = action_authority(request)
    snapshot = current_snapshot(
        hostaway_id,
        language,
        purpose,
        client=client,
        require_phone=destination is None,
        capture_contact=destination is not None,
    )
    if destination is not None:
        snapshot = apply_destination(snapshot, destination)
        if (
            snapshot["manual_destination"]["channel"] == "email"
            and not settings.EMAIL_DELIVERY_ENABLED
        ):
            raise ValidationError("إرسال البريد غير مفعل حاليًا؛ لم تُرسل رسالة.")
    authority = {
        "actor_id": auth.actor_id,
        "actor_ref": auth.actor_ref,
        "actor_role": auth.actor_role,
        "grant_id": auth.grant_id,
        "grant_version": auth.grant_version,
    }
    row = ManualGuestMessage.objects.create(
        requested_by=request.user,
        hostaway_reservation_id=hostaway_id,
        purpose=purpose,
        language=language,
        authority=authority,
        source_snapshot=snapshot,
        source_fingerprint=digest2(snapshot),
        internal_note=note,
    )
    from .direct_message_ownership import mark_new_manual

    mark_new_manual(row, created=True)
    return row


def verify_current(row, *, client=None):
    if not current_actor(row, row.authority):
        raise ValidationError("تغيّرت صلاحية المدير الذي جهّز الرسالة.")
    if timezone.now() >= row.created_at + timedelta(minutes=15):
        raise ValidationError("انتهت صلاحية المعاينة؛ جهّز رسالة جديدة بالبيانات الحالية.")
    destination = row.source_snapshot.get("manual_destination")
    fresh = current_snapshot(
        row.hostaway_reservation_id,
        row.language,
        row.purpose,
        client=client,
        require_phone=destination is None,
        capture_contact=destination is not None,
    )
    if destination is not None:
        fresh = apply_destination(fresh, destination)
    if not constant_time_compare(row.source_fingerprint, digest2(fresh)):
        raise ValidationError("تغيّرت بيانات الحجز أو المستلم؛ أعد التجهيز وراجع المعاينة الجديدة.")
    if template_ref(row) == "lsa_checkin_reminder_v1":
        from apps.reservations.website_text_access_v1 import reminder_matches

        if not reminder_matches(fresh["values"], timezone.now().timestamp()):
            raise ValidationError("لم يعد نص تذكير الغد مطابقًا للتاريخ الحالي؛ جهّز دليل الوصول.")
    return fresh


def capability(row):
    return signing.dumps(
        {"request_id": str(row.pk), "source_fingerprint": row.source_fingerprint}, salt=SALT
    )


def bootstrap(request_id, token):
    if not isinstance(token, str) or not 43 <= len(token) <= 2048:
        raise ValidationError("Invalid read capability")
    data = signing.loads(token, salt=SALT, max_age=120)
    row = ManualGuestMessage.objects.select_related("requested_by").get(pk=request_id)
    if data != {"request_id": str(row.pk), "source_fingerprint": row.source_fingerprint}:
        raise ValidationError("Read capability mismatch")
    return row


def enabled():
    from .direct_message_auth import enabled as direct_enabled

    return settings.ADMIN_GUEST_MESSAGES_YCLOUD_ENABLED is True or direct_enabled()


def available(row):
    from .direct_message_ownership import authorize, has_binding

    return (
        authorize(row, "guest_manual")
        if has_binding(row)
        else (settings.ADMIN_GUEST_MESSAGES_YCLOUD_ENABLED is True)
    )


def packet(row):
    value = {
        "request_id": str(row.pk),
        "delivery_id": str(row.pk),
        "booking_ref": "hostaway:" + str(row.hostaway_reservation_id),
        "property_source_family": "canonical:public.apartments_info",
        "listing_map_id": row.source_snapshot["listing_id"],
        "template_ref": template_ref(row),
        "language": row.language,
        "purpose": row.purpose,
        "not_before": iso(row.created_at),
        "expires_at": iso(row.created_at + timedelta(minutes=15)),
        "values": {
            k: v
            for k, v in row.source_snapshot["values"].items()
            if k not in {"timezone", "timezone_display"}
        }
        | {"booking_timezone": row.source_snapshot["values"]["timezone"]},
    }
    value["source_fingerprint"] = digest2(
        {
            "contract_version": "site01-admin-guest-message-packet-1",
            **value,
            "recipient_sha256": recipient_digest(row),
        }
    )
    value["preview_ref"] = row.preview.get("preview_ref") or None
    return value


def template_ref(row):
    mapping = {
        "booking_confirmation": "lsa_booking_confirmed_v2",
        "booking_change": "lsa_booking_updated_v2",
        "house_rules": "lsa_house_rules_v2",
        "checkin_guide": "lsa_sameday_checkin_guide_v1",
        "checkin_reminder": "lsa_sameday_checkin_guide_v1",
        "checkout_reminder": "lsa_checkout_reminder_v2",
        "payment_link": "lsa_payment_request_v2",
        "payment_confirmation": "lsa_payment_received_v2",
        "booking_cancellation": "lsa_booking_cancelled_v2",
        "loyalty_invitation": "lsa_loyalty_invitation_v2",
    }
    if row.purpose == "checkin_reminder":
        from apps.reservations.website_text_access_v1 import reminder_matches

        if reminder_matches(row.source_snapshot["values"], row.created_at.timestamp()):
            return "lsa_checkin_reminder_v1"
    if row.purpose in {"review_request", "review_reminder_2", "review_reminder_3"}:
        platform = row.source_snapshot["values"]["booking_platform"].casefold()
        channel = any(name in platform for name in ("booking", "airbnb", "gathern", "جاذر"))
        number = {"review_request": 1, "review_reminder_2": 2, "review_reminder_3": 3}[row.purpose]
        return f"lsa_{'channel' if channel else 'google'}_review_{number}_v2"
    return mapping[row.purpose]


def digest_phone(value):
    import hashlib

    return hashlib.sha256(value.encode()).hexdigest()


def delivery_channel(row):
    return row.source_snapshot.get("manual_destination", {}).get("channel", "whatsapp")


def recipient_digest(row):
    if delivery_channel(row) == "email":
        from apps.reservations.website_template_selector_v2 import canonical2

        return digest_phone(
            canonical2(["email", row.source_snapshot["manual_destination"]["email"]])
        )
    return digest_phone(row.source_snapshot["recipient_e164"])


def apply_destination(snapshot, destination):
    from django.core.validators import validate_email

    from .invoice_forms import invoice_phone

    if not isinstance(destination, dict) or set(destination) != {
        "version",
        "channel",
        "phone",
        "email",
    }:
        raise ValidationError("المستلم البديل غير صالح.")
    if (
        type(destination["version"]) is not int
        or destination["version"] != 1
        or destination["channel"] not in {"whatsapp", "email"}
    ):
        raise ValidationError("قناة الإرسال غير معروفة.")
    selected = dict(destination)
    if selected["channel"] == "whatsapp":
        phone = selected["phone"] or snapshot["recipient_e164"]
        if not phone or invoice_phone(phone) != phone or selected["email"] is not None:
            raise ValidationError("اختر رقمًا دوليًا صالحًا للمستلم.")
    else:
        email = selected["email"]
        if not isinstance(email, str) or selected["phone"] is not None:
            raise ValidationError("اختر بريدًا صالحًا للمستلم.")
        validate_email(email)
        if email != email.strip().casefold() or len(email) > 254:
            raise ValidationError("راجع عنوان البريد الإلكتروني.")
        phone = None
    return {
        **snapshot,
        "booking_recipient_e164": snapshot["recipient_e164"],
        "manual_destination": selected,
        "recipient_e164": phone,
    }


def authorization(row, *, current=True, direct=False):
    from .direct_message_auth import legacy_retired
    from .direct_message_ownership import authorize, has_binding

    if not direct and legacy_retired():
        raise ValidationError("Legacy dispatch is retired")
    if not (
        authorize(row, "guest_manual")
        if direct
        else (settings.ADMIN_GUEST_MESSAGES_YCLOUD_ENABLED is True and not has_binding(row))
    ):
        raise ValidationError("Manual dispatch is disabled")
    if current:
        verify_current(row)
    value = packet(row)
    return {
        "contract_version": "site01_admin_guest_message_authorization_v1",
        "request_id": str(row.pk),
        "source_fingerprint": value["source_fingerprint"],
        "action_id": str(row.pk),
        "actor_ref": row.authority["actor_ref"],
        "actor_role": row.authority["actor_role"],
        "authorized_at": value["not_before"],
        "expires_at": value["expires_at"],
        "source_evidence_ref": digest2(
            [
                row.authority,
                str(row.pk),
                row.source_fingerprint,
                value["source_fingerprint"],
            ]
        ),
    }


def document(row, *, direct=False):
    value = {
        "contract_version": "site01-admin-guest-message-source-1",
        "packet": packet(row),
        "action_state": "confirmed" if row.confirmed_at else "preview",
        "recipient_e164": row.source_snapshot["recipient_e164"],
        "authorization": authorization(row, direct=direct),
    }
    if "manual_destination" in row.source_snapshot:
        value.update(
            contract_version="site01-admin-guest-message-source-2",
            delivery_channel=delivery_channel(row),
            recipient_email=row.source_snapshot["manual_destination"]["email"],
        )
    return value
