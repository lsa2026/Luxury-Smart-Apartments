"""Shared invitation claims. No provider writes, membership changes or points."""

import re
from contextlib import contextmanager
from datetime import timedelta
from uuid import UUID

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.accounts.models import VerifiedPhone
from apps.core.phone_numbers import normalize_phone_number
from apps.notifications.services.email import recipient_hmac
from apps.reservations.models import Reservation

from .models import JoinInvitation, Member
from .phone_gifts import phone_hash

SALT = "loyalty.n8n.invitation.claim.v1"
TTL = 300
IN_FLIGHT = {
    "queued",
    "sending",
    "accepted",
    "uncertain",
    "unknown",
    "delivered",
    "read",
    "handed_off",
}


@contextmanager
def invitation_lock():
    # Same lock as enrollment: checks and claims cannot race an enrollment commit.
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(190009, 8)")
        yield


def keyed(value):
    return salted_hmac("loyalty.invitation-registry.v1", value, algorithm="sha256").hexdigest()


def canonical_booking(value):
    value = str(value).strip()
    if value.startswith("hostaway:"):
        value = value[9:]
    if re.fullmatch(r"[1-9][0-9]{0,17}", value):
        booking = (
            Reservation.objects.select_related("booking_intent")
            .filter(hostaway_reservation_id=int(value))
            .first()
        )
        return "hostaway:" + str(int(value)), booking
    if value.startswith("site:"):
        value = value[5:]
    try:
        identifier = UUID(value)
    except (ValueError, TypeError) as exc:
        raise ValidationError("invalid_reservation_key") from exc
    booking = Reservation.objects.select_related("booking_intent").filter(pk=identifier).first()
    if not booking:
        raise ValidationError("reservation_not_found")
    return booking_key(booking), booking


def booking_key(booking):
    return (
        "hostaway:" + str(booking.hostaway_reservation_id)
        if booking.hostaway_reservation_id
        else "site:" + str(booking.pk)
    )


def member_exists(phone, email="", customer_id=None):
    query = Q()
    if phone:
        query |= Q(customer_id__in=VerifiedPhone.objects.filter(phone=phone).values("user_id"))
    if email:
        # Email is suppression evidence only, never identity proof or account access.
        query |= Q(customer__email__iexact=email)
    if customer_id:
        query |= Q(customer_id=customer_id)
    return bool(query and Member.objects.filter(query).exists())


def legacy_exists(key, phone, email, *, exclude=None):
    """Retain old manual receipts as evidence; do not backfill or rewrite history."""
    keys = (
        "owner_join_invitation",
        "owner_join_invitation_email",
        "owner_join_invitation_requests",
        "owner_join_invitation_email_requests",
    )
    query = Q()
    for field in keys:
        query |= Q(**{"loyalty_state__has_key": field})
    for booking in (
        Reservation.objects.filter(query)
        .only("id", "hostaway_reservation_id", "loyalty_state")
        .iterator()
    ):
        same_booking = booking_key(booking) == key
        for channel, state_key, requests_key in (
            ("whatsapp", keys[0], keys[2]),
            ("email", keys[1], keys[3]),
        ):
            rows = [("", booking.loyalty_state.get(state_key, {}))]
            rows += list(booking.loyalty_state.get(requests_key, {}).items())
            for request_id, row in rows:
                if exclude == (str(booking.pk), channel, request_id):
                    continue
                if row.get("status") not in IN_FLIGHT:
                    continue
                if (
                    same_booking
                    or (phone and row.get("phone_digest") == phone_hash(phone))
                    or (email and row.get("recipient_digest") == recipient_hmac(email))
                ):
                    return True
    return False


def competing(key, phone, email, customer_id=None, *, exclude_id=None):
    query = Q(reservation_key=key)
    if phone:
        query |= Q(phone_digest=phone_hash(phone))
    if email:
        query |= Q(email_digest=recipient_hmac(email))
    if customer_id:
        query |= Q(customer_id=customer_id)
    rows = JoinInvitation.objects.filter(query).exclude(pk=exclude_id)
    for row in rows:
        if row.state not in {"blocked", "queue_failed"}:
            # Unused claims expire; anything that could have reached a provider never does.
            if row.state == "claimed" and row.expires_at <= timezone.now():
                continue
            return row
    return None


def claim(
    *,
    key,
    phone,
    email,
    customer_id,
    language,
    event_id,
    source,
    origin,
    channel,
    exclude_legacy=None,
):
    """Caller holds invitation_lock. Same booking always retains its invitation UUID."""
    event_key = keyed(origin + ":" + source + ":" + event_id)
    old_event = JoinInvitation.objects.filter(event_key=event_key).first()
    if old_event and old_event.reservation_key != key:
        raise ValidationError("event_conflict")
    row = JoinInvitation.objects.filter(reservation_key=key).first()
    if member_exists(phone, email, customer_id):
        return "member", row
    if not phone and channel == "whatsapp":
        return "phone_missing", row
    if row and not (
        row.state in {"blocked", "queue_failed"}
        or row.state == "claimed"
        and row.expires_at <= timezone.now()
        or row.state == "claimed"
        and row.event_key == event_key
    ):
        return "duplicate", row
    if competing(key, phone, email, customer_id, exclude_id=row.pk if row else None):
        return "duplicate", None
    if legacy_exists(key, phone, email, exclude=exclude_legacy):
        return "duplicate", row
    if (
        row
        and row.state == "claimed"
        and row.event_key == event_key
        and row.expires_at > timezone.now()
    ):
        if row.phone != phone or row.email != email or row.language != language:
            raise ValidationError("event_payload_conflict")
        return "eligible", row
    values = dict(
        phone=phone,
        email=email,
        phone_digest=phone_hash(phone) if phone else "",
        email_digest=recipient_hmac(email) if email else "",
        customer_id=customer_id,
        language=language,
        event_key=event_key,
        source=source,
        origin=origin,
        channel=channel,
        state="claimed",
        expires_at=timezone.now() + timedelta(seconds=TTL),
    )
    if row:
        for name, value in values.items():
            setattr(row, name, value)
        row.generation += 1
        row.save()
    else:
        row = JoinInvitation.objects.create(reservation_key=key, **values)
    return "eligible", row


def ticket(row):
    return signing.dumps(
        {"id": str(row.pk), "phone": row.phone_digest, "generation": row.generation}, salt=SALT
    )


def day_use_booking_key(stay):
    """One inventory identity across day-use, ordinary and external invitations."""
    from apps.reservations.day_use_hostaway import booking_state, hostaway_first
    from apps.reservations.models import DayUseStay

    if not isinstance(stay, DayUseStay):
        raise ValidationError("day_use_source_required")
    operation = booking_state(stay)
    identifier = str(operation.get("reservation_id", ""))
    if (
        not hostaway_first(stay)
        or operation.get("state") != "confirmed"
        or not re.fullmatch(r"[1-9][0-9]{0,17}", identifier)
    ):
        raise ValidationError("day_use_booking_not_verified")
    return "hostaway:" + identifier


def consume(
    row,
    *,
    phone,
    proof=None,
    exclude_legacy=None,
    morning_stay=None,
    day_use_stay=None,
    day_use_payment_event_id=None,
    telegram_stay_message=None,
    website_message_expectation=None,
    direct_source_relay=None,
):
    """One send permit only. Lost preflight responses MUST NOT trigger a provider POST."""
    if direct_source_relay is not None:
        if row.channel != "ycloud" or any(
            value is not None
            for value in (
                proof,
                exclude_legacy,
                morning_stay,
                day_use_stay,
                day_use_payment_event_id,
                telegram_stay_message,
                website_message_expectation,
            )
        ):
            raise ValidationError("direct_invitation_permit_conflict")
    elif website_message_expectation is not None:
        if row.channel != "ycloud" or any(
            value is not None
            for value in (
                proof,
                exclude_legacy,
                morning_stay,
                day_use_stay,
                day_use_payment_event_id,
                telegram_stay_message,
            )
        ):
            raise ValidationError("website_invitation_permit_conflict")
    elif row.channel == "ycloud":
        raise ValidationError("website_invitation_permit_required")
    if proof is not None:
        try:
            data = signing.loads(proof, salt=SALT, max_age=TTL)
        except signing.BadSignature as exc:
            raise ValidationError("ticket_invalid_or_expired") from exc
        if data != {"id": str(row.pk), "phone": row.phone_digest, "generation": row.generation}:
            raise ValidationError("ticket_mismatch")
    if row.phone != phone:
        raise ValidationError("phone_changed")
    if direct_source_relay is not None:
        from apps.reservations.morning07_booking_invitation import validate_direct_permit

        validate_direct_permit(row, direct_source_relay, phone)
        booking = None
    elif website_message_expectation is not None:
        from apps.reservations.website_loyalty_source_v2 import validate_permit

        validate_permit(row, website_message_expectation, phone)
        booking = None
    elif telegram_stay_message is not None:
        from apps.reservations.telegram_stay_financial import validate_loyalty_permit

        validate_loyalty_permit(row, telegram_stay_message, phone)
        booking = None
    elif day_use_stay is not None:
        from apps.reservations import day_use_loyalty
        from apps.reservations.day_use08_payments import invitation_allowed, verified_facts
        from apps.reservations.models import DayUseStay

        if morning_stay is not None or not isinstance(day_use_stay, DayUseStay):
            raise ValidationError("day_use_source_required")
        # Never trust mutable fields on a supplied model instance as payment proof.
        stay = (
            DayUseStay.objects.select_for_update()
            .select_related("property")
            .filter(pk=day_use_stay.pk)
            .first()
        )
        if stay is None:
            raise ValidationError("day_use_source_required")
        if (
            row.source != "day_use08"
            or row.origin != "website"
            or row.reservation_key != day_use_booking_key(stay)
            or row.phone != normalize_phone(stay.guest_phone)
            or row.email.casefold() != stay.guest_email.casefold()
            or row.language != stay.guest_language
            or not verified_facts(stay)
            or not day_use_payment_event_id
            or not invitation_allowed(day_use_payment_event_id, stay)
            or not day_use_loyalty.core_delivered(
                stay, stay.communication_revision, reconcile_uncertain=True
            )
            or stay.ends_at <= timezone.now()
        ):
            raise ValidationError("day_use_invitation_not_verified")
        booking = None
    elif row.source == "day_use08" or day_use_payment_event_id is not None:
        raise ValidationError("day_use_source_required")
    elif morning_stay is not None:
        from apps.reservations.morning07_communications import verified_payment

        if (
            morning_stay.environment != "production"
            or row.reservation_key != "morning07:" + str(morning_stay.pk)
            or morning_stay.status != "paid"
            or morning_stay.ends_at <= timezone.now()
            or not verified_payment(morning_stay)
        ):
            raise ValidationError("morning_payment_not_verified")
        booking = None
    else:
        _, booking = canonical_booking(row.reservation_key)
    current_customer = (
        booking.booking_intent.customer_id if booking and booking.booking_intent_id else None
    )
    if member_exists(row.phone, row.email, row.customer_id) or member_exists(
        row.phone, row.email, current_customer
    ):
        if row.state == "claimed":
            row.state = "blocked"
            row.save(update_fields=["state", "updated_at"])
        return "member"
    if row.state != "claimed":
        return "duplicate"
    if (
        row.origin == "n8n"
        and booking
        and (
            booking.source_type == "direct_website"
            or booking.is_test
            or booking.normalized_status in booking.CLOSED_STATUSES
        )
    ):
        row.state = "blocked"
        row.save(update_fields=["state", "updated_at"])
        return "blocked"
    if row.expires_at <= timezone.now():
        raise ValidationError("claim_expired")
    if competing(
        row.reservation_key, row.phone, row.email, row.customer_id, exclude_id=row.pk
    ) or legacy_exists(row.reservation_key, row.phone, row.email, exclude=exclude_legacy):
        row.state = "blocked"
        row.save(update_fields=["state", "updated_at"])
        return "duplicate"
    row.state = "unknown"
    row.dispatched_at = timezone.now()
    row.save(update_fields=["state", "dispatched_at", "updated_at"])
    return "eligible"


def record(row, state, provider_id=""):
    if row.channel == "ycloud" and (not isinstance(provider_id, str) or len(provider_id) > 512):
        raise ValidationError("provider_id_invalid")
    if state not in {
        "accepted",
        "unknown",
        "delivered",
        "read",
        "failed",
        "queue_failed",
        "blocked",
        "handed_off",
    }:
        raise ValidationError("invalid_status")
    if (
        row.channel == "workgroup_manual"
        and state not in {"handed_off", "unknown", "blocked", "queue_failed"}
    ) or (row.channel != "workgroup_manual" and state == "handed_off"):
        raise ValidationError("invalid_channel_outcome")
    if state in {"accepted", "delivered", "read"} and row.origin == "n8n" and not provider_id:
        raise ValidationError("provider_id_required")
    if row.provider_id and provider_id and row.provider_id != provider_id:
        raise ValidationError("provider_id_conflict")
    if row.dispatched_at is None and state not in {"queue_failed", "blocked"}:
        raise ValidationError("preflight_required")
    ranks = {"unknown": 0, "failed": 0, "handed_off": 1, "accepted": 1, "delivered": 2, "read": 3}
    history = {"status": state, "at": timezone.now().isoformat()}
    if history["status"] not in {h["status"] for h in row.outcomes}:
        row.outcomes = row.outcomes + [history]
    if ranks.get(state, 0) >= ranks.get(row.state, 0):
        row.state = state
    row.provider_id = row.provider_id or provider_id
    row.save(update_fields=["state", "outcomes", "provider_id", "updated_at"])


def normalize_phone(value):
    if not value:
        return ""
    try:
        return normalize_phone_number(value, default_region="SA")
    except (ValueError, TypeError):
        return ""
