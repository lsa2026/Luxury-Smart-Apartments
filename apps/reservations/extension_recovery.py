"""Explicit repricing of an extension blocked before its first provider attempt."""

from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.payments.models import OfflinePaymentReceipt, PaymentAttempt, ReservationPaymentRequest
from apps.properties.models import Property

from .models import (
    BookingIntent,
    BookingQuote,
    ManualBookingDraft,
    Reservation,
    StayExtension,
    StayExtensionChain,
)
from .services.availability import AvailabilityRequest, AvailabilityService
from .services.booking import create_quote_for_property
from .signing import verify_quote_fingerprint


@dataclass(frozen=True)
class ExtensionRepriceResult:
    code: str


def can_reprice(extension):
    """Read-only UI hint. Every mutation rechecks under the creation locks."""
    if (
        not extension.reservation_id
        or extension.ownership_acknowledged
        or extension.state != "creating"
        or extension.chain.review_required
        or extension.draft.status not in {"expired", "ready_for_payment", "quoted"}
    ):
        return False
    reservation, draft = extension.reservation, extension.draft
    intent = reservation.booking_intent
    operation = reservation.hostaway_operations.filter(operation_type="create_reservation").first()
    if (
        reservation.hostaway_reservation_id
        or reservation.is_test
        or draft.property_id != extension.chain.property_id
        or reservation.hostaway_listing_map_id != extension.chain.property.hostaway_listing_map_id
        or reservation.normalized_status != Reservation.Status.AWAITING_PAYMENT
        or reservation.payment_status not in {"", "unpaid"}
        or intent.status != BookingIntent.Status.AWAITING_PAYMENT
        or intent.quote_id != draft.quote_id
        or not operation
        or operation.status != "blocked"
        or operation.error_code != "extension_ownership_requires_review"
        or operation.attempt_count
        or operation.started_at
        or operation.completed_at
        or operation.hostaway_reservation_id
        or reservation.total_price != intent.total_price
        or intent.total_price != draft.final_total_price
        or intent.payment_amount_sar != draft.payment_amount_sar
        or reservation.hostaway_operations.exclude(operation_type="create_reservation")
        .filter(status__in=["unknown", "in_progress"])
        .exists()
        or extension.events.exists()
        or PaymentAttempt.objects.filter(booking_intent=intent).exists()
        or ReservationPaymentRequest.objects.filter(reservation=reservation).exists()
        or OfflinePaymentReceipt.objects.filter(reservation=reservation).exists()
    ):
        return False
    for field in ("property_id", "check_in", "check_out", "guests", "currency"):
        if getattr(draft, field) != getattr(intent, field) or getattr(draft, field) != getattr(
            reservation, field
        ):
            return False
    from .stay_extensions import chain_context

    state = chain_context(extension.chain)
    return (
        state["chain_state"] != "review"
        and state["terminal_hostaway_reservation_id"] == extension.previous_hostaway_reservation_id
    )


def _locked(extension_id):
    """Property fences provider admission; draft fences administrative review."""
    hint = StayExtension.objects.select_related("draft").get(pk=extension_id)
    Property.objects.select_for_update().get(pk=hint.draft.property_id)
    draft = (
        ManualBookingDraft.objects.select_for_update().select_related("quote").get(pk=hint.draft_id)
    )
    chain = StayExtensionChain.objects.select_for_update().get(pk=hint.chain_id)
    extension = StayExtension.objects.select_for_update().get(pk=extension_id)
    reservation = Reservation.objects.select_for_update().get(pk=extension.reservation_id)
    intent = BookingIntent.objects.select_for_update().get(pk=reservation.booking_intent_id)
    list(reservation.hostaway_operations.select_for_update().order_by("id"))
    extension.draft, extension.chain, extension.reservation = draft, chain, reservation
    reservation.booking_intent = intent
    return extension


def creation_snapshot_current(reservation):
    """Caller holds the property fence, both before ACK and provider admission."""
    extension = (
        StayExtension.objects.select_related("draft__quote")
        .filter(reservation_id=reservation.pk)
        .first()
    )
    if extension is None:
        return True
    draft = extension.draft
    current = Reservation.objects.select_related("booking_intent").get(pk=reservation.pk)
    intent = current.booking_intent
    return (
        draft.status == ManualBookingDraft.Status.READY_FOR_PAYMENT
        and draft.quote.status == BookingQuote.Status.CONSUMED
        and not draft.quote.is_expired
        and verify_quote_fingerprint(draft.quote)
        and intent.quote_id == draft.quote_id == reservation.booking_intent.quote_id
        and current.total_price
        == reservation.total_price
        == intent.total_price
        == draft.final_total_price
        and all(
            getattr(current, field) == getattr(reservation, field) == getattr(intent, field)
            for field in ("property_id", "check_in", "check_out", "guests", "currency")
        )
    )


def reprice(extension_id, *, actor, availability_service=None, source_reader=None):
    """Refresh price only. Never ACK, reset a ledger, create a booking, or send."""
    extension = StayExtension.objects.select_related(
        "chain__property", "draft", "reservation__booking_intent"
    ).get(pk=extension_id)
    if not can_reprice(extension):
        return ExtensionRepriceResult("creation_requires_review")
    expected = (
        extension.draft.quote_id,
        extension.chain_id,
        extension.chain.revision,
        extension.reservation_id,
        extension.reservation.booking_intent_id,
    )
    from .stay_extensions import eligible_source, read_source, source_snapshot

    try:
        raw = (source_reader or read_source)(extension.previous_hostaway_reservation_id)
        eligible_source(raw)
        if source_snapshot(raw) != extension.previous_snapshot:
            return ExtensionRepriceResult("source_changed")
        request = AvailabilityRequest(
            property=extension.chain.property,
            check_in=extension.draft.check_in,
            check_out=extension.draft.check_out,
            guests=extension.draft.guests,
        )
        if availability_service is None:
            with AvailabilityService() as service:
                availability = service.check(request, bypass_cache=True)
        else:
            availability = availability_service.check(request, bypass_cache=True)
        if not availability.is_available or availability.quote is None:
            return ExtensionRepriceResult("unavailable")
    except Exception:
        return ExtensionRepriceResult("source_requires_review")
    with transaction.atomic():
        extension = _locked(extension_id)
        draft, reservation = extension.draft, extension.reservation
        if not can_reprice(extension) or expected != (
            draft.quote_id,
            extension.chain_id,
            extension.chain.revision,
            extension.reservation_id,
            reservation.booking_intent_id,
        ):
            return ExtensionRepriceResult("creation_requires_review")
        previous = draft.quote
        from .manual_bookings import _owner_quote_hash

        quote = create_quote_for_property(
            availability,
            property_obj=extension.chain.property,
            session_hash=_owner_quote_hash(actor),
            selected_display_currency=availability.quote.currency,
        )
        from apps.core.assisted_attribution import replace_quote_binding

        replace_quote_binding(previous, quote, manual_draft_id=draft.pk)
        draft.quote = quote
        draft.currency = quote.currency
        draft.system_total_price = draft.final_total_price = quote.total_price
        draft.payment_amount_sar = quote.payment_amount_sar
        draft.selected_display_currency = quote.selected_display_currency
        draft.exchange_rate_snapshot = dict(quote.exchange_rate_snapshot)
        draft.price_source = ManualBookingDraft.PriceSource.SYSTEM
        draft.price_override_reason = ""
        draft.status = ManualBookingDraft.Status.QUOTED
        draft.availability_checked_at = timezone.now()
        draft.expires_at = quote.expires_at
        draft.full_clean()
        draft.save()
        intent = reservation.booking_intent
        intent.quote = quote
        for field in (
            "currency",
            "payment_amount_sar",
            "selected_display_currency",
            "exchange_rate_snapshot",
        ):
            setattr(intent, field, getattr(draft, field))
        intent.total_price = quote.total_price
        intent.save()
        reservation.currency, reservation.total_price = quote.currency, quote.total_price
        reservation.save(update_fields=["currency", "total_price", "updated_at"])
        previous.status = BookingQuote.Status.INVALIDATED
        previous.invalidated_at = timezone.now()
        previous.save(update_fields=["status", "invalidated_at", "updated_at"])
    return ExtensionRepriceResult("rechecked")


def approve_reprice(extension_id, *, reviewed_quote_id):
    """Explicit review of the new price, before the existing creation path."""
    with transaction.atomic():
        extension = _locked(extension_id)
        draft = extension.draft
        if (
            not can_reprice(extension)
            or str(draft.quote_id) != str(reviewed_quote_id)
            or draft.status != ManualBookingDraft.Status.QUOTED
            or draft.quote.status != BookingQuote.Status.ACTIVE
            or draft.quote.is_expired
            or not verify_quote_fingerprint(draft.quote)
        ):
            return False
        draft.quote.status = BookingQuote.Status.CONSUMED
        draft.quote.consumed_at = timezone.now()
        draft.quote.save(update_fields=["status", "consumed_at", "updated_at"])
        draft.status = ManualBookingDraft.Status.READY_FOR_PAYMENT
        draft.save(update_fields=["status", "updated_at"])
    return True
