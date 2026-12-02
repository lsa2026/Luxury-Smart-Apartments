"""Bearer-authenticated access to the existing unpaid manual-booking workflow."""

import hashlib
import json
import re
import uuid
from decimal import Decimal
from functools import wraps

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt

from apps.notifications.services.audit import record_audit
from apps.properties.models import Property
from apps.reservations.references import booking_number

from . import sama_booking_payment as guest_payment
from .manual_bookings import (
    create_manual_booking_draft,
    create_manual_booking_in_hostaway,
    finalize_manual_booking_draft,
)
from .models import ManualBookingDraft, Reservation
from .operations_forms import ManualBookingAvailabilityForm, ManualBookingFinalizeForm
from .services.sama_guest_context import canonical_phone, current_guest_context
from .services.sama_guest_history import guest_history as read_guest_history
from .services.sama_next_availability import next_availability as read_next_availability

ACTOR = "sama-booking-agent"


def response(code, http_status=200, **fields):
    result = JsonResponse({"code": code, **fields}, status=http_status)
    result["Cache-Control"] = "no-store"
    return result


def authenticated(method, *, max_body_bytes=8192, availability=None):
    def decorate(view):
        @csrf_exempt
        @wraps(view)
        def secured(request, *args, **kwargs):
            available = settings.SAMA_BOOKING_ENABLED if availability is None else availability()
            if not available:
                return response("disabled", 503)
            if not request.is_secure():
                return response("https_required", 403)
            digest = settings.SAMA_BOOKING_KEY_SHA256
            authorization = request.headers.get("Authorization", "")
            if not re.fullmatch(r"[0-9a-f]{64}", digest) or not re.fullmatch(
                r"Bearer [0-9a-f]{64}", authorization
            ):
                return response("unauthorized", 401)
            supplied = hashlib.sha256(authorization[7:].encode()).hexdigest()
            if not constant_time_compare(digest, supplied):
                return response("unauthorized", 401)
            if request.method != method:
                return response("method_not_allowed", 405)
            if method == "POST" and (
                request.content_type != "application/json" or len(request.body) > max_body_bytes
            ):
                return response("invalid_request", 400)
            try:
                return view(request, *args, **kwargs)
            except Exception:
                # Never echo exception URLs, secrets, submitted guest data or provider bodies.
                return response("review_required", 503)

        return secured

    return decorate


def payload(request, fields):
    try:
        value = json.loads(request.body, object_pairs_hook=guest_payment.strict_object)
    except (ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) and set(value) == set(fields) else None


def actor():
    user, created = get_user_model().objects.get_or_create(username=ACTOR)
    if created:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    if not user.is_active or user.is_staff or user.is_superuser or user.has_usable_password():
        raise ValueError("Unexpected service identity configuration.")
    return user


def draft_for(request_id):
    return (
        ManualBookingDraft.objects.select_related("property", "quote", "created_by")
        .filter(sama_request_id=request_id, created_by__username=ACTOR)
        .first()
    )


def snapshot(draft):
    reservation = Reservation.objects.filter(booking_intent__quote=draft.quote).first()
    return {
        "request_id": str(draft.sama_request_id),
        "reference": draft.public_reference,
        "property_slug": draft.property.slug,
        "check_in": draft.check_in.isoformat(),
        "check_out": draft.check_out.isoformat(),
        "guests": draft.guests,
        "total": format(draft.system_total_price.quantize(Decimal("0.01")), ".2f"),
        "currency": draft.currency,
        "expires_at": draft.expires_at.isoformat(),
        "status": draft.status,
        "confirmation_started": draft.sama_confirmation_started_at is not None,
        "hostaway_created": bool(reservation and reservation.hostaway_reservation_id),
        "accounting_result": draft.sama_accounting_result,
        "reservation_reference": booking_number(reservation),
        "booking_contract_version": guest_payment.current_contract(draft),
        "language": draft.guest_language,
        "payment": guest_payment.payment_snapshot(draft, reservation),
    }


@authenticated("GET")
def health(request):
    return response(
        "ready",
        actor=ACTOR,
        capabilities=[
            "prepare",
            "confirm_unpaid",
            "confirm_address_payment_link",
            "complete_created_payment_link",
            "status",
            "guest_context",
            "guest_history",
            "next_availability",
            "day_use_availability",
        ]
        + (["guest_invoices"] if getattr(settings, "SAMA_INVOICES_ENABLED", False) else []),
        booking_contract={
            "version": guest_payment.VERSION,
            "billing_address_fields": list(guest_payment.BILLING_FIELDS),
            "billing_country": "explicit_iso_alpha2",
            "guest_payment_links_ready": guest_payment.ready(),
            "legacy": "status_only_except_explicit_created_payment",
        },
    )


@authenticated("GET")
def day_use_availability(request):
    from .services.sama_day_use_availability import availability

    if request.GET or request.body:
        return response("invalid_request", 400)
    result, status_code = availability()
    result = JsonResponse(result, status=status_code)
    result["Cache-Control"] = "no-store, private"
    result["Referrer-Policy"] = "no-referrer"
    return result


@authenticated("POST")
def guest_context(request):
    # Read-only POST keeps the guest number out of URLs and access logs.
    data = payload(request, ("phone",))
    if (
        data is None
        or not isinstance(data["phone"], str)
        or not re.fullmatch(r"\+[1-9][0-9]{7,14}", data["phone"])
        or canonical_phone(data["phone"]) != data["phone"]
    ):
        return response("invalid_request", 400)
    return response(**current_guest_context(data["phone"]))


@authenticated("POST")
def guest_history(request):
    data = payload(request, ("phone",))
    if (
        data is None
        or not isinstance(data["phone"], str)
        or not re.fullmatch(r"\+[1-9][0-9]{7,14}", data["phone"])
        or canonical_phone(data["phone"]) != data["phone"]
    ):
        return response("invalid_request", 400)
    return response(**read_guest_history(data["phone"]))


@authenticated("POST")
def next_availability(request):
    data = payload(request, ("property_slug", "check_in", "check_out", "guests"))
    if data is None or not isinstance(data["property_slug"], str):
        return response("invalid_request", 400)
    if any(data[k] is not None and not isinstance(data[k], str) for k in ("check_in", "check_out")):
        return response("invalid_request", 400)
    property_obj = Property.objects.public().filter(slug=data["property_slug"]).first()
    if property_obj is None:
        return response("invalid_property", 400)
    try:
        result = read_next_availability(
            property_obj, data["check_in"], data["check_out"], data["guests"]
        )
    except (ValueError, TypeError):
        return response("invalid_request", 400)
    return response(**result)


@authenticated("POST")
def prepare(request):
    fields = ("request_id", "property_slug", "check_in", "check_out", "guests")
    data = payload(request, (*fields, "language"))
    if data is None:
        data = payload(request, fields)  # Existing v1 requests can only recover their old status.
    if data is None or type(data["guests"]) is not int or not 1 <= data["guests"] <= 20:
        return response("invalid_request", 400)
    if any(not isinstance(data[name], str) for name in data if name != "guests"):
        return response("invalid_request", 400)
    try:
        request_id = uuid.UUID(data["request_id"])
    except (ValueError, TypeError, AttributeError):
        return response("invalid_request", 400)
    language = data.get("language")
    if language is not None and language not in {"ar", "en", "fr"}:
        return response("invalid_request", 400)
    try:
        fingerprint = guest_payment.prepare_fingerprint(data)
        legacy_fingerprint = guest_payment.prepare_fingerprint(
            {name: data[name] for name in fields}, legacy=True
        )
    except (ValueError, TypeError):
        return response("invalid_stay", 400)
    existing = draft_for(request_id)
    if existing:
        if existing.sama_request_fingerprint not in {fingerprint, legacy_fingerprint}:
            return response("idempotency_conflict", 409)
        return response("prepared", booking=snapshot(existing))
    if language is None:
        return response("booking_contract_required", 400)
    property_obj = Property.objects.filter(
        slug=data["property_slug"], is_visible=True, hostaway_is_active=True
    ).first()
    if property_obj is None:
        return response("invalid_property", 400)
    form = ManualBookingAvailabilityForm({**data, "property": property_obj.pk})
    if not form.is_valid():
        return response("invalid_stay", 400)
    if (form.cleaned_data["check_out"] - form.cleaned_data["check_in"]).days > 366:
        return response("invalid_stay", 400)
    request.user = actor()
    try:
        with transaction.atomic():
            result = create_manual_booking_draft(
                property_obj=property_obj,
                check_in=form.cleaned_data["check_in"],
                check_out=form.cleaned_data["check_out"],
                guests=form.cleaned_data["guests"],
                actor=request.user,
            )
            if result.draft is None:
                return response(result.code, 409)
            draft = result.draft
            draft.sama_request_id = request_id
            draft.sama_request_fingerprint = fingerprint
            draft.guest_language = language
            draft.save(
                update_fields=[
                    "sama_request_id",
                    "sama_request_fingerprint",
                    "guest_language",
                    "updated_at",
                ]
            )
            record_audit(
                request=request,
                action="sama.booking_prepared",
                object_type="ManualBookingDraft",
                object_reference=draft.public_reference,
                summary="Sama prepared a live quote; inventory remains unreserved.",
                metadata={"source": "sama", "status": draft.status},
            )
    except IntegrityError:
        existing = draft_for(request_id)
        if existing and existing.sama_request_fingerprint == fingerprint:
            return response("prepared", booking=snapshot(existing))
        return response("idempotency_conflict", 409)
    return response("prepared", booking=snapshot(draft))


@authenticated("GET")
def status(request, request_id):
    draft = draft_for(request_id)
    return response("status", booking=snapshot(draft)) if draft else response("not_found", 404)


@authenticated("POST")
def confirm(request, request_id):
    base_fields = {
        "guest_first_name",
        "guest_last_name",
        "guest_email",
        "guest_phone",
        "accepted_total",
        "currency",
        "terms_accepted",
    }
    try:
        data = json.loads(request.body, object_pairs_hook=guest_payment.strict_object)
    except (ValueError, UnicodeError):
        return response("invalid_request", 400)
    if isinstance(data, dict) and data.get("operation") == "complete_created_payment":
        return guest_payment.complete_created_payment(request, request_id, data)
    v2_fields = base_fields | {"contract_version", "billing_address"}
    if not isinstance(data, dict) or set(data) not in (
        base_fields,
        v2_fields,
        v2_fields | {"guest_language"},
    ):
        return response("invalid_request", 400)
    if data["terms_accepted"] is not True or not isinstance(data["accepted_total"], str):
        return response("guest_confirmation_required", 400)
    with transaction.atomic():
        draft = (
            ManualBookingDraft.objects.select_for_update()
            .select_related("quote")
            .filter(sama_request_id=request_id, created_by__username=ACTOR)
            .first()
        )
        if draft is None:
            return response("not_found", 404)
        if guest_payment.current_contract(draft) != guest_payment.VERSION:
            # Old created stays retain their status, but no old quote or
            # accounting attempt is adopted by the new payment-link producer.
            if draft.status == ManualBookingDraft.Status.BOOKED_AWAITING_PAYMENT:
                return response("booked_awaiting_payment", booking=snapshot(draft))
            return response("legacy_booking_requires_admin", 409, booking=snapshot(draft))
        if draft.status == ManualBookingDraft.Status.BOOKED_AWAITING_PAYMENT:
            return response("booked_awaiting_payment", booking=snapshot(draft))
        if draft.sama_confirmation_started_at is not None:
            return response("review_required", 409, booking=snapshot(draft))
        billing = data.get("billing_address")
        if (
            data.get("contract_version") != guest_payment.VERSION
            or not isinstance(billing, dict)
            or set(billing) != set(guest_payment.BILLING_FIELDS)
            or any(not isinstance(value, str) for value in billing.values())
        ):
            return response("billing_address_required", 400)
        if any(not isinstance(data[name], str) for name in base_fields - {"terms_accepted"}):
            return response("invalid_guest_details", 400)
        language = data.get("guest_language", draft.guest_language)
        if not isinstance(language, str) or language != draft.guest_language:
            return response("invalid_guest_details", 400)
        total = format(draft.system_total_price.quantize(Decimal("0.01")), ".2f")
        if data["currency"] != draft.currency or data["accepted_total"] != total:
            return response("price_confirmation_required", 409, booking=snapshot(draft))
        form = ManualBookingFinalizeForm(
            {**data, **billing, "guest_language": language, "final_total_price": total},
            draft=draft,
            require_address=True,
        )
        if not form.is_valid():
            return response("invalid_guest_details", 400, invalid_fields=sorted(form.errors))
        if not guest_payment.ready():
            return response("guest_payment_link_unavailable", 503)
        result = finalize_manual_booking_draft(
            draft_id=draft.pk, guest_data=form.cleaned_data, final_total_price=Decimal(total)
        )
        if result.code != "ready_for_payment":
            return response(result.code, 409)
        draft.sama_confirmation_started_at = timezone.now()
        draft.save(update_fields=["sama_confirmation_started_at", "updated_at"])
    # Persist before the external write. Reconcile uncertain results; never replay them.
    created = create_manual_booking_in_hostaway(draft_id=draft.pk)
    if created.code not in {"created", "already_created"} or created.reservation is None:
        return response("review_required", 409)
    try:
        guest_payment.queue_new_link(created.reservation)
        payment_code = "requested"
    except Exception:
        payment_code = "review_required"
    draft.refresh_from_db()
    request.user = draft.created_by
    record_audit(
        request=request,
        action="sama.booking_created",
        object_type="ManualBookingDraft",
        object_reference=draft.public_reference,
        summary="Sama created an unpaid stay and requested the existing guest payment link.",
        metadata={"source": "sama", "status": payment_code},
    )
    return response("booked_awaiting_payment", booking=snapshot(draft))
