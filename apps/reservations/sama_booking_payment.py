"""New Sama quotes use the existing address and guest payment-link domains."""

import base64
import hashlib
import json
import uuid
from datetime import date

VERSION = "site01-sma-address-payment-2"
LEGACY_VERSION = "site01-sma-booking-1"
FINGERPRINT_PREFIX = "sma2:"
BILLING_FIELDS = (
    "billing_street1",
    "billing_city",
    "billing_state",
    "billing_country",
    "billing_postcode",
)
CONTINUATION_ACTION = "sama.created_payment_requested"


def strict_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate_field")
        result[key] = value
    return result


def prepare_fingerprint(data, *, legacy=False):
    value = (
        data
        if legacy
        else {
            "contract_version": VERSION,
            "request": {
                **data,
                "request_id": str(uuid.UUID(data["request_id"])),
                "check_in": date.fromisoformat(data["check_in"]).isoformat(),
                "check_out": date.fromisoformat(data["check_out"]).isoformat(),
            },
        }
    )
    digest = hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())
    if legacy:
        return digest.hexdigest()
    # Full 256-bit digest plus a durable version tag fits the existing 64-char field.
    return FINGERPRINT_PREFIX + base64.urlsafe_b64encode(digest.digest()).decode().rstrip("=")


def current_contract(draft):
    """The persisted fingerprint fences old drafts without stamping them."""
    # Property slugs and presentation metadata may later change. They cannot turn
    # a new request into a legacy one or adopt an untagged historical fingerprint.
    return (
        VERSION
        if draft.sama_request_fingerprint.startswith(FINGERPRINT_PREFIX)
        and len(draft.sama_request_fingerprint) == len(FINGERPRINT_PREFIX) + 43
        else LEGACY_VERSION
    )


def ready():
    from apps.payments.hyperpay.exceptions import HyperPayError
    from apps.payments.payment_links import require_enabled
    from apps.payments.payment_request_source import active_for_new

    try:
        require_enabled()
    except HyperPayError:
        return False
    return active_for_new()


def payment_snapshot(draft, reservation):
    if current_contract(draft) != VERSION:
        from apps.notifications.models import AuditLog

        if not AuditLog.objects.filter(
            action=CONTINUATION_ACTION,
            object_type="ManualBookingDraft",
            object_reference=draft.public_reference,
            metadata__source=f"{VERSION}:{draft.sama_request_id}",
        ).exists():
            return None
    payment = delivery = None
    if reservation:
        payment = (
            reservation.payment_requests.filter(modification_request__isnull=True)
            .order_by("-created_at")
            .first()
        )
        if payment:
            delivery = payment.deliveries.filter(kind="link").order_by("-sequence").first()
    state = "not_requested" if reservation is None else "requires_review"
    if payment and payment.status != "open":
        state = payment.status
    elif delivery:
        state = delivery.status
    return {
        "state": state,
        "link_created": payment is not None,
        "request_id": str(payment.pk) if payment else None,
        "request_status": payment.status if payment else None,
        "delivery_id": str(delivery.pk) if delivery else None,
        "delivery_status": delivery.status if delivery else None,
        "sequence": delivery.sequence if delivery else None,
    }


def queue_new_link(reservation):
    from apps.payments.payment_link_tasks import queue_delivery
    from apps.payments.payment_links import issue_request

    if not ready():
        raise ValueError("guest_payment_link_unavailable")
    payment = issue_request(reservation.pk)
    # Same original logical slot, including failure or uncertainty; no staff resend.
    return queue_delivery(payment.pk, kind="link", resend=False)


def complete_created_payment(request, request_id, data):
    """Explicit address completion on a verified existing SMA stay; never rebook."""
    from decimal import Decimal

    from django.db import transaction

    from apps.notifications.models import AuditLog
    from apps.notifications.services.audit import record_audit
    from apps.payments.hyperpay.exceptions import HyperPayError
    from apps.payments.models import PaymentAttempt
    from apps.payments.payment_links import _eligible
    from apps.reservations.booking_forms import BillingAddressForm
    from apps.reservations.models import BookingIntent, ManualBookingDraft, Reservation
    from apps.reservations.sama_booking_api import ACTOR, actor, response, snapshot
    from apps.reservations.services.sama_guest_context import canonical_phone

    keys = {
        "operation",
        "contract_version",
        "billing_address",
        "guest_phone",
        "accepted_total",
        "currency",
        "terms_accepted",
    }
    billing = data.get("billing_address")
    if (
        set(data) != keys
        or data.get("contract_version") != VERSION
        or not isinstance(billing, dict)
        or set(billing) != set(BILLING_FIELDS)
        or any(not isinstance(value, str) for value in billing.values())
        or any(
            not isinstance(data[name], str)
            for name in ("guest_phone", "accepted_total", "currency")
        )
        or data.get("terms_accepted") is not True
    ):
        return response("invalid_request", 400)
    form = BillingAddressForm(billing)
    if not form.is_valid():
        return response("invalid_guest_details", 400, invalid_fields=sorted(form.errors))
    with transaction.atomic():
        draft = (
            ManualBookingDraft.objects.select_for_update()
            .select_related("quote")
            .filter(
                sama_request_id=request_id,
                created_by__username=ACTOR,
            )
            .first()
        )
        if draft is None:
            return response("not_found", 404)
        reservation = (
            Reservation.objects.select_for_update()
            .select_related("booking_intent")
            .filter(
                booking_intent__quote_id=draft.quote_id,
            )
            .first()
        )
        if (
            draft.status != ManualBookingDraft.Status.BOOKED_AWAITING_PAYMENT
            or reservation is None
            or not reservation.hostaway_reservation_id
            or reservation.normalized_status != Reservation.Status.CONFIRMED
            or reservation.property_id != draft.property_id
            or reservation.check_in != draft.check_in
            or reservation.check_out != draft.check_out
        ):
            return response("created_payment_requires_review", 409)
        intent = reservation.booking_intent
        phone = canonical_phone(data["guest_phone"])
        if not phone or phone != canonical_phone(intent.guest_phone):
            return response("created_payment_requires_review", 409)
        if (
            data["accepted_total"]
            != format(reservation.total_price.quantize(Decimal("0.01")), ".2f")
            or data["currency"] != reservation.currency
        ):
            return response("price_confirmation_required", 409, booking=snapshot(draft))
        prior = AuditLog.objects.filter(
            action=CONTINUATION_ACTION,
            object_type="ManualBookingDraft",
            object_reference=draft.public_reference,
            metadata__source=f"{VERSION}:{draft.sama_request_id}",
        ).exists()
        if prior:
            return response("payment_link_status", booking=snapshot(draft))
        # No change to any issued link, attempted collection or uncertain financial identity.
        if (
            intent.status != BookingIntent.Status.AWAITING_PAYMENT
            or reservation.payment_requests.exists()
            or PaymentAttempt.objects.filter(booking_intent=intent).exists()
        ):
            return response("created_payment_requires_review", 409)
        try:
            _eligible(reservation)  # Same current financial guards as the administration.
        except (ValueError, HyperPayError):
            return response("created_payment_requires_review", 409)
        if not ready():
            return response("guest_payment_link_unavailable", 503)
        request.user = actor()
        for name, value in form.cleaned_data.items():
            setattr(intent, name, value)
        intent.save(update_fields=[*BILLING_FIELDS, "updated_at"])
        draft.billing_address = dict(form.cleaned_data)
        draft.save(update_fields=["billing_address", "updated_at"])
        delivery = queue_new_link(reservation)
        record_audit(
            request=request,
            action=CONTINUATION_ACTION,
            object_type="ManualBookingDraft",
            object_reference=draft.public_reference,
            summary="Guest explicitly completed an existing SMA booking address and payment link.",
            metadata={
                "source": f"{VERSION}:{draft.sama_request_id}",
                "report": str(delivery.request_id),
                "status": "requested",
            },
        )
        return response("payment_link_requested", booking=snapshot(draft))
