"""Local-only reservation modification requests with live revalidation."""

import re
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.html import strip_tags

from apps.integrations.hostaway.availability_validators import PriceQuote
from apps.integrations.hostaway.exceptions import HostawayError
from apps.loyalty.settlements import priced_nights
from apps.payments.currency import CurrencyError, CurrencyService

from ..models import BookingModificationRequest, Reservation
from .availability import (
    AVAILABLE,
    AvailabilityRequest,
    AvailabilityService,
    evaluate_calendar,
    evaluate_shortened_stay_calendar,
)
from .booking import sanitized_components
from .host_policy import check_in_datetime, listing_timezone, policy_blocker
from .owner_settlement import settlement_blocker, settlement_for
from .stay_lifecycle import cancellation_blocker


@dataclass(frozen=True, slots=True)
class ModificationCreation:
    code: str
    request: BookingModificationRequest | None = None


@dataclass(frozen=True, slots=True)
class ModificationRevalidation:
    code: str
    quote: PriceQuote | None = None


class ModificationService:
    """Creates local requests only; it has no Hostaway write methods."""

    def __init__(
        self,
        *,
        availability_service: AvailabilityService | None = None,
        currency_service: CurrencyService | None = None,
    ) -> None:
        self.availability_service = availability_service or AvailabilityService()
        self._owns_service = availability_service is None
        self.currency_service = currency_service or CurrencyService()
        self._owns_currency_service = currency_service is None

    def close(self) -> None:
        if self._owns_service:
            self.availability_service.close()
        if self._owns_currency_service:
            self.currency_service.close()

    def __enter__(self) -> "ModificationService":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def create_extension_quote(
        self,
        reservation: Reservation,
        *,
        new_check_out: date,
        session_hash: str,
        reason: str = "",
        owner_override: bool = False,
    ) -> ModificationCreation:
        blocker = _base_blocker(reservation, session_hash, owner_override=owner_override)
        if blocker:
            return ModificationCreation(blocker)
        if (
            settings.BOOKING_LAUNCH_FLEXIBLE_CANCELLATION_ENABLED
            and not owner_override
            and timezone.now() >= check_in_datetime(reservation.property, reservation.check_in)
            and not _loyalty_booking(reservation)
        ):
            return ModificationCreation("cancellation_after_check_in_not_allowed")
        if new_check_out <= reservation.check_out:
            return ModificationCreation("extension_must_add_nights")
        added_nights = (new_check_out - reservation.check_out).days
        if added_nights > settings.BOOKING_EXTENSION_MAX_NIGHTS:
            return ModificationCreation("extension_limit_exceeded")
        assert reservation.property is not None
        refusal = policy_blocker(
            reservation.property,
            check_in=reservation.check_in,
            check_out=new_check_out,
            arrival_changed=False,
        )
        if refusal:
            return ModificationCreation(refusal)
        try:
            calendar = self.availability_service.fetch_calendar(
                property_obj=reservation.property,
                start_date=reservation.check_out,
                end_date=new_check_out,
                bypass_cache=True,
            )
            reason_code = evaluate_calendar(
                calendar.document.days,
                check_in=reservation.check_out,
                check_out=new_check_out,
                existing_check_in=reservation.check_in,
            )
            if reason_code != AVAILABLE:
                return ModificationCreation(reason_code)
            quote = self.availability_service.client.calculate_price(
                reservation.property.hostaway_listing_id,
                check_in=reservation.check_in,
                check_out=new_check_out,
                guests=reservation.guests,
                bypass_currency_cache=True,
                currency_override=reservation.property.price_currency_override,
            )
        except (HostawayError, ValueError):
            return ModificationCreation("hostaway_temporarily_unavailable")
        return self._persist_priced_request(
            reservation,
            request_type=BookingModificationRequest.RequestType.EXTEND_STAY,
            new_check_in=reservation.check_in,
            new_check_out=new_check_out,
            new_guests=reservation.guests,
            session_hash=session_hash,
            reason=reason,
            quote=quote,
            night_prices=_extension_nights(reservation, calendar.document, quote),
            owner_override=owner_override,
        )

    def create_change_quote(
        self,
        reservation: Reservation,
        *,
        new_check_in: date,
        new_check_out: date,
        new_guests: int,
        session_hash: str,
        reason: str = "",
        owner_override: bool = False,
    ) -> ModificationCreation:
        blocker = _base_blocker(reservation, session_hash, owner_override=owner_override)
        if blocker:
            return ModificationCreation(blocker)
        if (
            new_check_in == reservation.check_in
            and new_guests == reservation.guests
            and new_check_out > reservation.check_out
        ):
            # The existing Hostaway stay already occupies its original nights.
            # Never test them as inventory for a second, overlapping booking.
            return self.create_extension_quote(
                reservation,
                new_check_out=new_check_out,
                session_hash=session_hash,
                reason=reason,
                owner_override=owner_override,
            )
        if new_check_out <= new_check_in:
            return ModificationCreation("invalid_dates")
        if new_guests <= 0:
            return ModificationCreation("invalid_guests")
        if (
            owner_override
            and new_check_in == reservation.check_in
            and new_guests == reservation.guests
            and new_check_out < reservation.check_out
        ):
            validation, night_prices = self._shortening_quote(reservation, new_check_out)
            if validation.code != "ready":
                return ModificationCreation(validation.code)
            return self._persist_priced_request(
                reservation,
                request_type=BookingModificationRequest.RequestType.CHANGE_DATES,
                new_check_in=new_check_in,
                new_check_out=new_check_out,
                new_guests=new_guests,
                session_hash=session_hash,
                reason=reason,
                quote=validation.quote,
                night_prices=night_prices,
                owner_override=owner_override,
            )
        assert reservation.property is not None
        refusal = policy_blocker(
            reservation.property,
            check_in=new_check_in,
            check_out=new_check_out,
        )
        if refusal:
            return ModificationCreation(refusal)
        capacity = reservation.property.person_capacity
        if capacity and new_guests > capacity:
            return ModificationCreation("capacity_exceeded")
        if new_check_in == reservation.check_in and new_check_out == reservation.check_out:
            request_type = BookingModificationRequest.RequestType.CHANGE_GUESTS
        else:
            request_type = BookingModificationRequest.RequestType.CHANGE_DATES
        availability_request = AvailabilityRequest(
            property=reservation.property,
            check_in=new_check_in,
            check_out=new_check_out,
            guests=new_guests,
        )
        owner_earlier_arrival = (
            owner_override
            and new_check_in < reservation.check_in
            and new_check_out == reservation.check_out
            and new_guests == reservation.guests
        )
        if owner_earlier_arrival:
            result = self.availability_service.check_earlier_arrival(
                availability_request, reservation
            )
        else:
            result = self.availability_service.check(availability_request, bypass_cache=True)
        if not result.is_available or result.quote is None:
            return ModificationCreation(result.reason_code)
        return self._persist_priced_request(
            reservation,
            request_type=request_type,
            new_check_in=new_check_in,
            new_check_out=new_check_out,
            new_guests=new_guests,
            session_hash=session_hash,
            reason=reason,
            quote=result.quote,
            night_prices=priced_nights(result),
            owner_override=owner_override,
            owner_earlier_arrival=owner_earlier_arrival,
        )

    def set_owner_final_total(
        self,
        modification: BookingModificationRequest,
        *,
        final_total: Decimal,
    ) -> ModificationCreation:
        """Apply the owner's final amount to the latest live quote.

        new_total is the amount that will be written to Hostaway. The
        original Hostaway quote remains in quote_snapshot["system_total"] so
        payment revalidation can still detect a live pricing change.
        """

        final_total = Decimal(final_total).quantize(Decimal("0.01"))
        with transaction.atomic():
            Reservation.objects.select_for_update().get(pk=modification.reservation_id)
            locked = (
                BookingModificationRequest.objects.select_for_update(of=("self",))
                .select_related("reservation", "reservation__booking_intent")
                .filter(pk=modification.pk)
                .first()
            )
            if locked is None:
                return ModificationCreation("not_found")
            if locked.request_type == BookingModificationRequest.RequestType.CANCEL_RESERVATION:
                return ModificationCreation("not_price_editable", locked)
            if (
                locked.status
                not in {
                    BookingModificationRequest.Status.AWAITING_PAYMENT,
                    BookingModificationRequest.Status.PENDING_ADMIN_APPROVAL,
                    BookingModificationRequest.Status.READY_FOR_HOSTAWAY,
                }
                or locked.hostaway_operations.exists()
            ):
                return ModificationCreation("not_price_editable", locked)
            latest = (
                locked.reservation.modification_requests.exclude(
                    request_type=BookingModificationRequest.RequestType.CANCEL_RESERVATION
                )
                .order_by("-requested_at", "-pk")
                .first()
            )
            if latest is None or latest.pk != locked.pk:
                return ModificationCreation("modification_superseded", locked)
            if (
                locked.reservation.check_in != locked.old_check_in
                or locked.reservation.check_out != locked.old_check_out
                or locked.reservation.total_price != locked.old_total
                or locked.reservation.guests != locked.old_guests
            ):
                return ModificationCreation("reservation_changed", locked)
            if locked.is_expired:
                return ModificationCreation("expired", locked)
            if final_total < Decimal("0"):
                return ModificationCreation("invalid_price", locked)

            system_total = _system_total_from_snapshot(locked)
            blocker = settlement_blocker(locked.reservation)
            if blocker:
                return ModificationCreation(blocker, locked)
            difference = final_total - locked.old_total
            settlement = settlement_for(locked.reservation, final_total)
            status = BookingModificationRequest.Status.READY_FOR_HOSTAWAY

            payment_amount_sar = None
            fx_snapshot: dict[str, object] = {}
            if settlement.due > 0:
                display_currency = (
                    locked.reservation.booking_intent.selected_display_currency
                    if locked.reservation.booking_intent_id
                    and locked.reservation.booking_intent.selected_display_currency
                    else "SAR"
                )
                try:
                    currency_quote = self.currency_service.create_quote(
                        source_amount=settlement.due,
                        source_currency=locked.currency,
                        display_currency=display_currency,
                        quote_created_at=timezone.now(),
                        quote_expires_at=locked.expires_at,
                    )
                except CurrencyError:
                    return ModificationCreation("fx_unavailable", locked)
                payment_amount_sar = currency_quote.payment_amount_sar
                fx_snapshot = dict(currency_quote.snapshot)

            snapshot = dict(locked.quote_snapshot)
            snapshot["system_total"] = format(system_total, "f")
            snapshot["owner_final_total"] = format(final_total, "f")
            if final_total != system_total:
                snapshot.pop("night_prices", None)
            snapshot["owner_settlement"] = {
                "paid": format(settlement.paid, "f"),
                "due": format(settlement.due, "f"),
                "refund": format(settlement.refund, "f"),
            }
            snapshot["fx"] = fx_snapshot
            locked.new_total = final_total
            locked.price_difference = difference
            locked.payment_amount_sar = payment_amount_sar
            locked.quote_snapshot = snapshot
            locked.status = status
            locked.approved_at = None
            locked.save(
                update_fields=[
                    "new_total",
                    "price_difference",
                    "payment_amount_sar",
                    "quote_snapshot",
                    "status",
                    "approved_at",
                    "updated_at",
                ]
            )
        return ModificationCreation("priced", locked)

    @staticmethod
    def create_cancellation_request(
        reservation: Reservation,
        *,
        session_hash: str,
        reason: str = "",
        owner_override: bool = False,
    ) -> ModificationCreation:
        if not settings.BOOKING_CANCELLATION_REQUEST_ENABLED:
            return ModificationCreation("cancellation_requests_disabled")
        from django.core.exceptions import ValidationError

        from apps.loyalty.settlements import cancellation_plan

        with transaction.atomic():
            reservation = (
                Reservation.objects.select_for_update(of=("self",))
                .select_related("property", "booking_intent")
                .get(pk=reservation.pk)
            )
            blocker = _base_blocker(reservation, session_hash, owner_override=owner_override)
            if blocker:
                return ModificationCreation(blocker)
            blocker = cancellation_blocker(reservation)
            if blocker:
                return ModificationCreation(blocker)
            key = _idempotency_key(
                reservation,
                BookingModificationRequest.RequestType.CANCEL_RESERVATION,
                None,
                None,
                None,
                session_hash,
            )
            existing = BookingModificationRequest.objects.filter(idempotency_key=key).first()
            if existing:
                return ModificationCreation("idempotent", existing)
            try:
                cancellation_plan(reservation)
            except ValidationError:
                return ModificationCreation("loyalty_departure_evidence_required")
            request = BookingModificationRequest(
                reservation=reservation,
                request_type=BookingModificationRequest.RequestType.CANCEL_RESERVATION,
                status=(
                    BookingModificationRequest.Status.READY_FOR_HOSTAWAY
                    if settings.BOOKING_AUTOMATIC_CANCELLATION_ENABLED
                    else BookingModificationRequest.Status.PENDING_ADMIN_APPROVAL
                ),
                old_check_in=reservation.check_in,
                old_check_out=reservation.check_out,
                old_guests=reservation.guests,
                old_total=reservation.total_price,
                price_difference=Decimal("0"),
                currency=reservation.currency,
                reason=_clean_reason(reason),
                quote_snapshot={},
                idempotency_key=key,
                session_key_hash=session_hash,
                expires_at=BookingModificationRequest.default_expiry(),
            )
            request.full_clean()
            request.save(force_insert=True)
            from apps.notifications.services.events import handle_modification_created

            transaction.on_commit(lambda: handle_modification_created(request.pk))
        return ModificationCreation("created", request)

    def revalidate_for_payment(
        self,
        modification: BookingModificationRequest,
    ) -> ModificationRevalidation:
        """Recheck inventory and the full trusted price immediately before payment."""

        reservation = modification.reservation
        if (
            modification.status != BookingModificationRequest.Status.AWAITING_PAYMENT
            or modification.is_expired
            or reservation.normalized_status != Reservation.Status.CONFIRMED
            or modification.new_check_in is None
            or modification.new_check_out is None
            or modification.new_guests is None
            or modification.new_total is None
            or modification.old_check_in != reservation.check_in
            or modification.old_check_out != reservation.check_out
            or modification.old_guests != reservation.guests
            or modification.old_total != reservation.total_price
            or modification.currency != reservation.currency
            or reservation.property is None
        ):
            return ModificationRevalidation("modification_not_payable")
        return self._revalidate_quote(modification)

    def revalidate_extension_for_execution(
        self, modification: BookingModificationRequest
    ) -> ModificationRevalidation:
        """Recheck an owner-priced extension before its Hostaway write."""
        reservation = modification.reservation
        if (
            modification.request_type != BookingModificationRequest.RequestType.EXTEND_STAY
            or modification.new_check_in != reservation.check_in
            or modification.new_guests != reservation.guests
            or modification.new_check_out is None
            or modification.new_check_out <= reservation.check_out
            or modification.old_check_in != reservation.check_in
            or modification.old_check_out != reservation.check_out
            or modification.old_guests != reservation.guests
            or modification.old_total != reservation.total_price
            or modification.currency != reservation.currency
            or modification.new_total is None
            or reservation.property is None
        ):
            return ModificationRevalidation("reservation_changed")
        return self._revalidate_quote(modification)

    def revalidate_shortening_for_execution(
        self, modification: BookingModificationRequest
    ) -> ModificationRevalidation:
        """Recheck a departure-only reduction before any external write."""
        reservation = modification.reservation
        if (
            not is_stay_shortening(modification)
            or modification.old_check_in != reservation.check_in
            or modification.old_check_out != reservation.check_out
            or modification.old_guests != reservation.guests
            or modification.old_total != reservation.total_price
            or modification.currency != reservation.currency
            or modification.new_total is None
            or reservation.property is None
        ):
            return ModificationRevalidation("reservation_changed")
        return self._revalidate_quote(modification)

    def revalidate_earlier_arrival_for_execution(
        self, modification: BookingModificationRequest
    ) -> ModificationRevalidation:
        from .owner_settlement import owner_change_blocker

        blocker = owner_change_blocker(modification)
        if blocker:
            return ModificationRevalidation(blocker)
        return self._revalidate_quote(modification)

    def _shortening_quote(
        self, reservation: Reservation, new_check_out: date
    ) -> tuple[ModificationRevalidation, dict]:
        property_obj = reservation.property
        if not reservation.check_in < new_check_out < reservation.check_out:
            return ModificationRevalidation("invalid_dates"), {}
        zone = listing_timezone(property_obj) or timezone.get_current_timezone()
        if new_check_out < timezone.now().astimezone(zone).date():
            return ModificationRevalidation("past_check_out"), {}
        refusal = policy_blocker(
            property_obj,
            check_in=reservation.check_in,
            check_out=new_check_out,
            arrival_changed=False,
        )
        if refusal:
            return ModificationRevalidation(refusal), {}
        try:
            calendar = self.availability_service.fetch_calendar(
                property_obj=property_obj,
                start_date=reservation.check_in,
                end_date=new_check_out,
                bypass_cache=True,
            )
            reason = evaluate_shortened_stay_calendar(
                calendar.document.days,
                check_in=reservation.check_in,
                check_out=new_check_out,
            )
            if reason != AVAILABLE:
                return ModificationRevalidation(reason), {}
            quote = self.availability_service.client.calculate_price(
                property_obj.hostaway_listing_id,
                check_in=reservation.check_in,
                check_out=new_check_out,
                guests=reservation.guests,
                bypass_currency_cache=True,
                currency_override=property_obj.price_currency_override,
            )
        except (HostawayError, ValueError):
            return ModificationRevalidation("hostaway_temporarily_unavailable"), {}
        try:
            night_prices = priced_nights(
                SimpleNamespace(quote=quote, calendar_document=calendar.document)
            )
        except ValueError:
            # A trusted total may lack an exact lodging-only nightly allocation.
            # Keep the quote without inventing evidence for loyalty settlement.
            night_prices = {}
        return ModificationRevalidation("ready", quote), night_prices

    def _revalidate_quote(
        self, modification: BookingModificationRequest
    ) -> ModificationRevalidation:
        reservation = modification.reservation
        try:
            if is_stay_shortening(modification):
                validation, _ = self._shortening_quote(reservation, modification.new_check_out)
                if validation.code != "ready":
                    return validation
                quote = validation.quote
            elif modification.request_type == BookingModificationRequest.RequestType.EXTEND_STAY:
                calendar = self.availability_service.fetch_calendar(
                    property_obj=reservation.property,
                    start_date=reservation.check_out,
                    end_date=modification.new_check_out,
                    bypass_cache=True,
                )
                reason_code = evaluate_calendar(
                    calendar.document.days,
                    check_in=reservation.check_out,
                    check_out=modification.new_check_out,
                    existing_check_in=reservation.check_in,
                )
                if reason_code != AVAILABLE:
                    return ModificationRevalidation(reason_code)
                quote = self.availability_service.client.calculate_price(
                    reservation.property.hostaway_listing_id,
                    check_in=modification.new_check_in,
                    check_out=modification.new_check_out,
                    guests=modification.new_guests,
                    bypass_currency_cache=True,
                    currency_override=reservation.property.price_currency_override,
                )
            else:
                request = AvailabilityRequest(
                    property=reservation.property,
                    check_in=modification.new_check_in,
                    check_out=modification.new_check_out,
                    guests=modification.new_guests,
                )
                if is_owner_earlier_arrival(modification):
                    refusal = policy_blocker(
                        reservation.property, check_in=request.check_in, check_out=request.check_out
                    )
                    if refusal:
                        return ModificationRevalidation(refusal)
                    result = self.availability_service.check_earlier_arrival(request, reservation)
                else:
                    result = self.availability_service.check(request, bypass_cache=True)
                if not result.is_available or result.quote is None:
                    return ModificationRevalidation(result.reason_code)
                quote = result.quote
        except (HostawayError, ValueError):
            return ModificationRevalidation("hostaway_temporarily_unavailable")

        if quote.currency != modification.currency:
            return ModificationRevalidation("currency_changed", quote)
        system_total = _system_total_from_snapshot(modification)
        if (
            quote.total_price != system_total
            or modification.new_total - reservation.total_price != modification.price_difference
        ):
            return ModificationRevalidation("price_changed", quote)
        return ModificationRevalidation("ready", quote)

    def _persist_priced_request(
        self,
        reservation: Reservation,
        *,
        request_type: str,
        new_check_in: date,
        new_check_out: date,
        new_guests: int,
        session_hash: str,
        reason: str,
        quote: object,
        night_prices: dict | None = None,
        owner_override: bool = False,
        owner_earlier_arrival: bool = False,
    ) -> ModificationCreation:
        if quote.currency != reservation.currency:
            return ModificationCreation("currency_changed")
        difference = quote.total_price - reservation.total_price
        key = _idempotency_key(
            reservation,
            request_type,
            new_check_in,
            new_check_out,
            new_guests,
            session_hash,
        )
        if owner_override:
            key = uuid.uuid4().hex
        existing = BookingModificationRequest.objects.filter(idempotency_key=key).first()
        if existing:
            return ModificationCreation("idempotent", existing)
        if difference > 0:
            status = BookingModificationRequest.Status.AWAITING_PAYMENT
        elif settings.BOOKING_AUTOMATIC_MODIFICATION_APPROVAL:
            # A decrease owes the guest money rather than collecting any, so it
            # applies straight away and leaves a refund obligation behind.
            status = BookingModificationRequest.Status.READY_FOR_HOSTAWAY
        else:
            status = BookingModificationRequest.Status.PENDING_ADMIN_APPROVAL
        # Measured to the hour the guest actually arrives, in the listing's own
        # timezone, so the window does not close a day early or late.
        arrival = check_in_datetime(reservation.property, reservation.check_in)
        cutoff = timedelta(hours=settings.BOOKING_MODIFICATION_CUTOFF_HOURS)
        if (
            not settings.BOOKING_AUTOMATIC_MODIFICATION_APPROVAL
            and arrival - timezone.now() <= cutoff
        ):
            status = BookingModificationRequest.Status.PENDING_ADMIN_APPROVAL
        now = timezone.now()
        expires_at = BookingModificationRequest.default_expiry()
        payment_amount_sar = None
        fx_snapshot: dict[str, object] = {}
        if difference > 0:
            display_currency = (
                reservation.booking_intent.selected_display_currency
                if reservation.booking_intent_id
                and reservation.booking_intent.selected_display_currency
                else "SAR"
            )
            try:
                currency_quote = self.currency_service.create_quote(
                    source_amount=difference,
                    source_currency=quote.currency,
                    display_currency=display_currency,
                    quote_created_at=now,
                    quote_expires_at=expires_at,
                )
            except CurrencyError:
                return ModificationCreation("fx_unavailable")
            payment_amount_sar = currency_quote.payment_amount_sar
            fx_snapshot = dict(currency_quote.snapshot)
        snapshot = {
            "night_prices": night_prices or {},
            "price_version": 2,
            "system_total": format(quote.total_price, "f"),
            "components": sanitized_components(quote),
            "operational_components": [
                {
                    "listing_fee_setting_id": item.listing_fee_setting_id,
                    "type": item.type[:50],
                    "name": item.name[:100],
                    "title": item.title[:200],
                    "alias": item.alias[:100],
                    "quantity": item.quantity,
                    "value": format(item.value, "f"),
                    "total": format(item.total, "f") if item.total is not None else None,
                    "is_included_in_total": item.is_included_in_total,
                    "is_mandatory": item.is_mandatory,
                    "is_deleted": item.is_deleted,
                }
                for item in quote.components
            ],
            "calculated_at": quote.calculated_at.isoformat(),
            "fx": fx_snapshot,
        }
        if owner_earlier_arrival:
            snapshot["owner_earlier_arrival"] = True
        request = BookingModificationRequest(
            reservation=reservation,
            request_type=request_type,
            status=status,
            old_check_in=reservation.check_in,
            old_check_out=reservation.check_out,
            new_check_in=new_check_in,
            new_check_out=new_check_out,
            old_guests=reservation.guests,
            new_guests=new_guests,
            old_total=reservation.total_price,
            new_total=quote.total_price,
            price_difference=difference,
            payment_amount_sar=payment_amount_sar,
            currency=quote.currency,
            reason=_clean_reason(reason),
            quote_snapshot=snapshot,
            idempotency_key=key,
            session_key_hash=session_hash,
            expires_at=expires_at,
        )
        request.full_clean()
        with transaction.atomic():
            current_reservation = Reservation.objects.select_for_update().get(pk=reservation.pk)
            if (
                current_reservation.check_in != reservation.check_in
                or current_reservation.check_out != reservation.check_out
                or current_reservation.total_price != reservation.total_price
            ):
                return ModificationCreation("reservation_changed")
            if reservation.modification_requests.filter(
                status__in=[
                    BookingModificationRequest.Status.PROCESSING,
                    BookingModificationRequest.Status.UNKNOWN,
                ]
            ).exists():
                return ModificationCreation("modification_in_progress")
            _supersede_open_change_requests(reservation)
            request.save(force_insert=True)
            from apps.notifications.services.events import handle_modification_created

            transaction.on_commit(lambda: handle_modification_created(request.pk))
        return ModificationCreation("created", request)


def _status_for_difference(difference: Decimal) -> str:
    if difference > 0:
        return BookingModificationRequest.Status.AWAITING_PAYMENT
    return BookingModificationRequest.Status.READY_FOR_HOSTAWAY


def is_owner_earlier_arrival(modification: BookingModificationRequest) -> bool:
    return (
        modification.quote_snapshot.get("owner_earlier_arrival") is True
        and modification.request_type == BookingModificationRequest.RequestType.CHANGE_DATES
        and modification.new_check_in is not None
        and modification.new_check_in < modification.old_check_in
        and modification.new_check_out == modification.old_check_out
        and modification.new_guests == modification.old_guests
    )


def is_stay_shortening(modification: BookingModificationRequest) -> bool:
    return (
        modification.request_type == BookingModificationRequest.RequestType.CHANGE_DATES
        and modification.new_check_in == modification.old_check_in
        and modification.new_guests == modification.old_guests
        and modification.new_check_out is not None
        and modification.old_check_in < modification.new_check_out < modification.old_check_out
    )


def _system_total_from_snapshot(modification: BookingModificationRequest) -> Decimal:
    raw_total = modification.quote_snapshot.get("system_total")
    if raw_total is None:
        return Decimal(
            modification.new_total if modification.new_total is not None else modification.old_total
        )
    try:
        return Decimal(str(raw_total))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(
            modification.new_total if modification.new_total is not None else modification.old_total
        )


def _supersede_open_change_requests(reservation: Reservation) -> None:
    open_statuses = {
        BookingModificationRequest.Status.DRAFT,
        BookingModificationRequest.Status.PENDING_REVALIDATION,
        BookingModificationRequest.Status.AWAITING_CUSTOMER_APPROVAL,
        BookingModificationRequest.Status.AWAITING_PAYMENT,
        BookingModificationRequest.Status.PENDING_ADMIN_APPROVAL,
        BookingModificationRequest.Status.READY_FOR_HOSTAWAY,
        BookingModificationRequest.Status.PRICE_CHANGED,
        BookingModificationRequest.Status.UNAVAILABLE,
        BookingModificationRequest.Status.FAILED,
    }
    (
        BookingModificationRequest.objects.select_for_update()
        .filter(
            reservation=reservation,
            status__in=open_statuses,
        )
        .exclude(request_type=BookingModificationRequest.RequestType.CANCEL_RESERVATION)
        .update(
            status=BookingModificationRequest.Status.SUPERSEDED,
            updated_at=timezone.now(),
        )
    )


def _loyalty_booking(reservation):
    from apps.loyalty.settlements import eligible

    return eligible(reservation)


def _extension_nights(reservation, calendar, quote):
    from types import SimpleNamespace

    from apps.integrations.hostaway.availability_validators import CalendarDay, CalendarDocument

    saved = reservation.loyalty_state.get("priced_nights", {})
    if not saved or saved.get("currency") != quote.currency:
        return {}
    prior = [
        CalendarDay(
            date=date.fromisoformat(row["date"]),
            price=Decimal(row["value"]),
            is_available=None,
            minimum_stay=None,
            maximum_stay=None,
            closed_on_arrival=None,
            closed_on_departure=None,
            status="contract",
        )
        for row in saved.get("nights", [])
    ]
    added = [day for day in calendar.days if reservation.check_out <= day.date < quote.check_out]
    return priced_nights(
        SimpleNamespace(
            quote=quote, calendar_document=CalendarDocument(tuple(prior + added), frozenset(), ())
        )
    )


def _base_blocker(
    reservation: Reservation,
    session_hash: str,
    *,
    owner_override: bool = False,
) -> str:
    orphaned_paid_reservation = (
        owner_override
        and reservation.normalized_status == Reservation.Status.READY_FOR_HOSTAWAY
        and reservation.hostaway_reservation_id is None
    )
    if (
        reservation.normalized_status != Reservation.Status.CONFIRMED
        and not (
            (owner_override or _loyalty_booking(reservation))
            and reservation.normalized_status == Reservation.Status.MODIFIED
        )
        and not orphaned_paid_reservation
    ):
        return "reservation_not_confirmed"
    if reservation.source_type != Reservation.SourceType.DIRECT_WEBSITE:
        return "external_channel_requires_admin"
    if reservation.booking_intent_id is None or reservation.property_id is None:
        return "direct_reservation_context_missing"
    if not owner_override and not constant_time_compare(
        reservation.booking_intent.session_key_hash,
        session_hash,
    ):
        return "not_found"
    return ""


def _idempotency_key(
    reservation: Reservation,
    request_type: str,
    check_in: date | None,
    check_out: date | None,
    guests: int | None,
    session_hash: str,
) -> str:
    values = (
        reservation.pk,
        request_type,
        check_in,
        check_out,
        guests,
        session_hash,
    )
    return salted_hmac("booking-modification.v1", repr(values)).hexdigest()


def _clean_reason(value: str) -> str:
    without_markup = strip_tags(value)
    return re.sub(r"\s+", " ", without_markup).strip()[:1000]
