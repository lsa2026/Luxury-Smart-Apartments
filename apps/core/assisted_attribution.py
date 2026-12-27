"""Consented link context, explicit private handoff and purchase enrichment only."""

import copy
import json
import logging
import re
import secrets
from datetime import datetime, timedelta
from urllib.parse import unquote

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from . import whatsapp_ad_click
from .attribution_models import AttributionHandoff, BookingAttribution

logger = logging.getLogger(__name__)

SESSION_KEY = "advertising_context_aa1"
TTL = timedelta(days=30)
PUBLIC_NAMES = {"core:home", "core:contact", "properties:list", "properties:detail"}
STAFF_SOURCES = {"unknown", "google_ads", "social", "referral", "returning", "other"}
SOURCES = {
    "google",
    "bing",
    "facebook",
    "instagram",
    "tiktok",
    "snapchat",
    "whatsapp",
    "email",
    "referral",
    "unknown",
}
MEDIUMS = {
    "cpc",
    "ppc",
    "paid_social",
    "social",
    "organic",
    "email",
    "referral",
    "messaging",
    "none",
    "unknown",
}
KNOWN_CAMPAIGNS = {"24262302633", "24262298844", "24426104371"}
FIELDS = (
    "attribution_version",
    "attribution_status",
    "closure_method",
    "acquisition_kind",
    "first_source",
    "first_medium",
    "first_campaign_id",
    "last_source",
    "last_medium",
    "last_campaign_id",
    "campaign_evidence",
    "origin_property_id",
    "market",
)
ENUMS = {
    "attribution_version": {"aa1"},
    "attribution_status": {"reference_linked", "session_linked", "staff_reported", "unknown"},
    "closure_method": {"self_service", "admin_whatsapp", "admin_other"},
    "acquisition_kind": {
        "new_booking",
        "stay_extension",
        "payment_revision",
        "partial_payment",
        "test",
        "unknown",
    },
    "campaign_evidence": {"tagged_id", "click_only", "none", "staff_reported"},
    "market": {"riyadh", "marrakech", "other"},
}


def consent(request):
    from .context_processors import _consent_from_cookie

    choice = _consent_from_cookie(request)
    return bool(
        choice
        and choice["analytics"]
        and not getattr(getattr(request, "user", None), "is_staff", False)
    )


def _digest(kind, value):
    return salted_hmac(f"aa1.{kind}", value).hexdigest()


def _slug(value, limit=200):
    value = str(value or "")
    return value if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value) and len(value) <= limit else ""


def _campaign_id(value):
    if not isinstance(value, str):
        return ""
    return value if re.fullmatch(r"[1-9][0-9]{0,19}", value) and value in KNOWN_CAMPAIGNS else ""


def context(request):
    data = request.session.get(SESSION_KEY, {})
    try:
        expires = datetime.fromisoformat(data["expires_at"])
        valid = timezone.is_aware(expires) and timezone.now() < expires
    except (KeyError, TypeError, ValueError):
        valid = False
    return (
        data
        if valid
        and consent(request)
        and data.get("consent", {}).get("version") == settings.COOKIE_CONSENT_VERSION
        else {}
    )


def capture(request, params, *, property_slug=""):
    """Never retain a full URL, click/browser id, keyword, guest field or referrer."""
    if not consent(request):
        return False
    now = timezone.now()
    data = context(request)
    campaign_id = _campaign_id(params.get("utm_id")) or _campaign_id(params.get("gad_campaignid"))
    source = str(params.get("utm_source", "")).lower()
    medium = str(params.get("utm_medium", "")).lower()
    source = source if source in SOURCES else "unknown"
    medium = medium if medium in MEDIUMS else "unknown"
    click_seen = params.get("click_id_seen") == "1" or any(
        bool(params.get(key)) for key in ("gclid", "gbraid", "wbraid")
    )
    tagged = bool(campaign_id or source != "unknown" or medium != "unknown" or click_seen)
    if data and not tagged:
        return True
    touch = {
        "source": source.lower() or "unknown",
        "medium": medium.lower() or "unknown",
        "campaign_id": campaign_id,
        "campaign_known": campaign_id in KNOWN_CAMPAIGNS,
        "campaign_evidence": "tagged_id" if campaign_id else "click_only" if click_seen else "none",
        "click_id_seen": click_seen,
        "property_id": _slug(property_slug),
        "captured_at": now.isoformat(),
    }
    raw = json.loads(unquote(request.COOKIES["lsa_cookie_consent"]))
    try:
        choice_at = datetime.fromisoformat(str(raw.get("timestamp", "")))
        choice_at = choice_at.isoformat() if timezone.is_aware(choice_at) else ""
    except ValueError:
        choice_at = ""
    if not data:
        data = {
            "journey_hash": _digest("journey", secrets.token_hex(16)),
            "first": touch,
            "expires_at": (now + TTL).isoformat(),
            "consent": {
                "analytics": True,
                "version": settings.COOKIE_CONSENT_VERSION,
                "recorded_at": now.isoformat(),
                "choice_at": choice_at,
            },
        }
    if tagged and not data.get("origin_captured"):
        # The first tagged entry may be the home page: preserve that unknown property.
        data["origin_property_id"] = touch["property_id"]
        data["origin_captured"] = True
    data["last"] = touch
    request.session[SESSION_KEY] = data
    try:
        whatsapp_ad_click.record(request, params, data, observed=now)
    except DatabaseError:
        logger.warning("Optional WhatsApp click evidence capture unavailable")
    return True


def withdraw(request):
    data = request.session.pop(SESSION_KEY, {})
    journey = data.get("journey_hash") if isinstance(data, dict) else ""
    if journey:
        now = timezone.now()
        with transaction.atomic():
            AttributionHandoff.objects.filter(journey_hash=journey, revoked_at=None).update(
                revoked_at=now
            )
            quotes = list(
                BookingAttribution.objects.filter(
                    journey_hash=journey, revoked_at=None
                ).values_list("quote_id", flat=True)
            )
            BookingAttribution.objects.filter(journey_hash=journey, revoked_at=None).update(
                revoked_at=now
            )
            whatsapp_ad_click.revoke(journey, explicit=True)
            if settings.ADS_SITE_FACTS_ENABLED and quotes:
                from apps.reservations.models import Reservation

                from .site_business_events import mark_site_events

                mark_site_events(
                    Reservation.objects.filter(booking_intent__quote_id__in=quotes).values_list(
                        "pk", flat=True
                    )
                )


def handoff(request):
    data = context(request)
    if not data:
        return ""
    # Derive an opaque reference per browser journey. A retry returns the
    # original snapshot and does not create a second bookable reference.
    code = "LSA-" + _digest("handoff-code-v2", data["journey_hash"])[:32].upper()
    row, _ = AttributionHandoff.objects.get_or_create(
        reference_hash=_digest("handoff", code),
        defaults={
            "journey_hash": data["journey_hash"],
            "snapshot": copy.deepcopy(data),
            "expires_at": min(timezone.now() + TTL, datetime.fromisoformat(data["expires_at"])),
        },
    )
    if (
        row.journey_hash != data["journey_hash"]
        or row.revoked_at
        or row.expires_at <= timezone.now()
    ):
        return ""
    return code


def lookup(code, *, for_update=False):
    code = str(code or "").strip().upper()
    if not re.fullmatch(r"LSA-[A-F0-9]{32}", code):
        raise ValidationError("تحقق من مرجع واتساب؛ لا تستخدم رقم الجوال أو رقم الحجز.")
    handoffs = AttributionHandoff.objects
    if for_update:
        handoffs = handoffs.select_for_update()
    row = handoffs.filter(reference_hash=_digest("handoff", code)).first()
    if row is None or row.revoked_at or row.expires_at <= timezone.now():
        raise ValidationError("مرجع واتساب غير صالح أو انتهت صلاحيته؛ لم يُثبت مصدر الإعلان.")
    return row


def anchor_fields(anchor):
    return {"BookingQuote": "quote", "MorningStay": "morning_stay", "DayUseStay": "day_use_stay"}[
        type(anchor).__name__
    ]


def bind_admin(anchor, *, code="", staff_source="unknown", actor=None):
    key = anchor_fields(anchor)
    if staff_source not in STAFF_SOURCES:
        raise ValidationError("مصدر الموظف غير معتمد.")
    with transaction.atomic():
        row = lookup(code) if code else None
        if row:
            row = AttributionHandoff.objects.select_for_update().get(pk=row.pk)
            if row.revoked_at or row.expires_at <= timezone.now():
                raise ValidationError("لم يعد مرجع واتساب صالحًا.")
            previous = BookingAttribution.objects.filter(handoff=row).first()
            if previous and getattr(previous, key + "_id") != anchor.pk:
                raise ValidationError("استُخدم المرجع لطلب آخر؛ لا يمكن نقله إلى ضيف آخر.")
            if row.created_at > anchor.created_at:
                raise ValidationError("المرجع أحدث من إنشاء الطلب؛ أعد إنشاء الطلب بالمصدر الصحيح.")
        existing = BookingAttribution.objects.filter(**{key: anchor}).first()
        if existing:
            if not code and staff_source == "unknown":
                return existing
            if (
                existing.handoff_id != (row.pk if row else None)
                or existing.staff_source != staff_source
            ):
                raise ValidationError("مصدر الطلب محفوظ؛ لا يُستبدل ضمن اعتماد بيانات الضيف.")
            return existing
        binding = BookingAttribution.objects.create(
            **{key: anchor},
            handoff=row,
            journey_hash=row.journey_hash if row else "",
            snapshot=copy.deepcopy(row.snapshot) if row else {},
            linkage="reference_linked"
            if row
            else "staff_reported"
            if staff_source != "unknown"
            else "unknown",
            closure_method="admin_whatsapp" if row else "admin_other",
            staff_source=staff_source,
            recorded_by=actor,
        )
        whatsapp_ad_click.claim(binding, row)
        return binding


def bind_session(request, quote):
    data = context(request)
    if data:
        BookingAttribution.objects.get_or_create(
            quote=quote,
            defaults={
                "snapshot": copy.deepcopy(data),
                "journey_hash": data["journey_hash"],
                "linkage": "session_linked",
                "closure_method": "self_service",
            },
        )


def existing_booking_reference_targets():
    from apps.reservations.models import Reservation

    return Reservation.objects.filter(
        hostaway_reservation_id__isnull=False,
        source_type=Reservation.SourceType.DIRECT_WEBSITE,
        normalized_status__in=Reservation.ACTIVE_STATUSES,
        is_test=False,
        booking_intent__isnull=False,
        stay_extension__isnull=True,
    )


def can_add_booking_reference(binding):
    return binding is None or (
        binding.linkage in {"unknown", "staff_reported"}
        and not binding.revoked_at
        and not binding.handoff_id
        and not binding.journey_hash
        and not binding.snapshot
    )


@transaction.atomic
def bind_existing_booking_reference(hostaway_id, *, code, actor):
    """Add a prior consented source to an existing booking without replacing evidence."""
    handoff = lookup(code, for_update=True)
    reservation = (
        existing_booking_reference_targets()
        .select_for_update(of=("self",))
        .select_related("booking_intent__quote")
        .filter(hostaway_reservation_id=hostaway_id)
        .first()
    )
    if reservation is None:
        raise ValidationError("ربط المرجع متاح لحجز موقع مؤكد وله طلب أصلي.")

    quote = reservation.booking_intent.quote
    if handoff.created_at > quote.created_at:
        raise ValidationError("مرجع الاستفسار أحدث من طلب الحجز.")
    consent_evidence = handoff.snapshot.get("consent", {})
    if (
        consent_evidence.get("analytics") is not True
        or consent_evidence.get("version") != settings.COOKIE_CONSENT_VERSION
    ):
        raise ValidationError("لا توجد موافقة قياس صالحة لهذا المرجع.")

    binding = BookingAttribution.objects.select_for_update().filter(quote=quote).first()
    if binding and binding.revoked_at:
        raise ValidationError("أُلغي إذن القياس لهذا الحجز.")
    if binding and binding.handoff_id == handoff.pk:
        return binding
    if BookingAttribution.objects.filter(handoff=handoff).exists():
        raise ValidationError("استُخدم هذا المرجع لحجز آخر.")
    if not can_add_booking_reference(binding):
        raise ValidationError("يوجد مصدر موثق لهذا الحجز بالفعل.")

    binding = binding or BookingAttribution(quote=quote)
    binding.handoff = handoff
    binding.journey_hash = handoff.journey_hash
    binding.snapshot = handoff.snapshot
    binding.linkage = "reference_linked"
    binding.closure_method = "admin_whatsapp"
    binding.recorded_by = actor
    binding.save()
    whatsapp_ad_click.claim(binding, handoff)
    return binding


def replace_quote_binding(old, new, *, manual_draft_id=None):
    """Repricing the same unconsumed owned quote is not a new guest/source."""
    from apps.reservations.models import BookingIntent, ManualBookingDraft

    with transaction.atomic():
        if BookingIntent.objects.filter(quote=old).exists():
            return
        row = BookingAttribution.objects.select_for_update().filter(quote=old).first()
        if row:
            same_manual_draft = (
                manual_draft_id is not None
                and ManualBookingDraft.objects.filter(
                    pk=manual_draft_id, quote=old, property_id=new.property_id
                ).exists()
            )
            if old.property_id != new.property_id or (
                old.session_key_hash != new.session_key_hash and not same_manual_draft
            ):
                raise ValidationError("لا يمكن نقل المصدر إلى طلب مختلف.")
            row.quote = new
            row.save(update_fields=["quote"])


def binding_summary(binding):
    """Only render on the existing access-controlled booking pages."""
    from apps.properties.models import Property

    from .templatetags.presentation import localized_property_name

    source_labels = {
        "google": "جوجل",
        "bing": "بينج",
        "facebook": "فيسبوك",
        "instagram": "إنستغرام",
        "tiktok": "تيك توك",
        "snapchat": "سناب شات",
        "whatsapp": "واتساب",
        "email": "البريد",
        "referral": "إحالة",
        "unknown": "غير معلوم",
    }
    campaign_labels = {
        "24262302633": "البحث العربي",
        "24262298844": "البحث الإنجليزي",
        "24426104371": "الأداء الأقصى",
    }
    data = binding.snapshot
    first, last = data.get("first", {}), data.get("last", {})
    origin = Property.objects.filter(slug=data.get("origin_property_id", "")).first()
    return {
        "label": {
            "reference_linked": "مرتبط بمرجع واتساب",
            "session_linked": "مرتبط بزيارة الموقع",
            "staff_reported": "إفادة الموظف فقط",
            "unknown": "المصدر غير معلوم",
        }.get(binding.linkage, "المصدر غير معلوم"),
        "first_source": source_labels.get(first.get("source"), "غير معلوم"),
        "last_source": source_labels.get(last.get("source"), "غير معلوم"),
        "first_campaign": campaign_labels.get(first.get("campaign_id"), "غير معلومة"),
        "last_campaign": campaign_labels.get(last.get("campaign_id"), "غير معلومة"),
        "origin_property": localized_property_name(origin) if origin else "غير معلومة",
        "staff_source": {
            "google_ads": "ذكر إعلان جوجل",
            "social": "ذكر وسائل التواصل",
            "referral": "توصية أو إحالة",
            "returning": "ضيف عائد",
            "other": "مصدر آخر",
        }.get(binding.staff_source, ""),
        "captured_at": first.get("captured_at", ""),
        "revoked": bool(binding.revoked_at),
    }


def purchase_fields(request, attempt, reservation):
    """Called only by paid-event preparation; does not create or emit a purchase."""
    from .context_processors import _consent_from_cookie

    if (
        request is None
        or getattr(getattr(request, "user", None), "is_staff", False)
        or not (_consent_from_cookie(request) or {}).get("analytics")
    ):
        return {}
    if (
        settings.HYPERPAY_ENVIRONMENT != "production"
        or attempt.provider != "hyperpay"
        or not attempt.verified_at
    ):
        return {}
    binding = BookingAttribution.objects.filter(quote_id=attempt.booking_intent.quote_id).first()
    place = reservation.property or attempt.booking_intent.property
    city = " ".join(
        str(getattr(place, key, "") or "").lower() for key in ("city", "city_en", "city_ar")
    )
    market = (
        "riyadh"
        if "riyadh" in city or "الرياض" in city
        else "marrakech"
        if "marrak" in city or "مراكش" in city
        else "other"
    )
    kind = (
        "test"
        if reservation.is_test
        else "stay_extension"
        if hasattr(reservation, "stay_extension")
        else "payment_revision"
        if attempt.modification_request_id
        or (attempt.payment_request_id and attempt.payment_request.modification_request_id)
        else "partial_payment"
        if attempt.payment_request_id
        and attempt.amount != attempt.booking_intent.payment_amount_sar
        else "new_booking"
    )
    result = {
        "attribution_version": "aa1",
        "attribution_status": "unknown",
        "closure_method": "self_service",
        "acquisition_kind": kind,
        "market": market,
        "campaign_evidence": "none",
    }
    if not binding:
        return result
    if binding.revoked_at:
        return {}
    result.update(attribution_status=binding.linkage, closure_method=binding.closure_method)
    data = binding.snapshot
    if binding.linkage == "staff_reported":
        result["campaign_evidence"] = "staff_reported"
    if (
        not data.get("consent", {}).get("analytics")
        or data.get("consent", {}).get("version") != settings.COOKIE_CONSENT_VERSION
    ):
        return result
    for prefix in ("first", "last"):
        touch = data.get(prefix, {})
        if touch.get("source") in SOURCES:
            result[f"{prefix}_source"] = touch["source"]
        if touch.get("medium") in MEDIUMS:
            result[f"{prefix}_medium"] = touch["medium"]
        if touch.get("campaign_id") in KNOWN_CAMPAIGNS:
            result[f"{prefix}_campaign_id"] = touch["campaign_id"]
    last = data.get("last", {})
    result["campaign_evidence"] = (
        "tagged_id"
        if result.get("last_campaign_id")
        else "click_only"
        if last.get("click_id_seen")
        else "none"
    )
    origin = data.get("origin_property_id")
    if origin and _slug(origin):
        result["origin_property_id"] = origin
    return result
