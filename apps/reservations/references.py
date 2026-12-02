"""Human-facing booking numbers. Internal references remain lookup keys only."""


def hostaway_number(value):
    """Accept only a genuine positive Hostaway numeric ID, never a channel code."""
    if type(value) is int:
        return str(value) if value > 0 else ""
    if isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) > 0:
        return str(int(value))
    return ""


def booking_number(subject):
    from .models import BookingIntent, BookingModificationRequest, ManualBookingDraft, Reservation

    if isinstance(subject, Reservation):
        return hostaway_number(subject.hostaway_reservation_id)
    if isinstance(subject, BookingModificationRequest):
        return booking_number(subject.reservation)
    if isinstance(subject, BookingIntent):
        if subject._state.adding:
            return ""
        return booking_number(getattr(subject, "reservation", None))
    if isinstance(subject, ManualBookingDraft):
        if subject._state.adding or not subject.quote_id:
            return ""
        reservation = Reservation.objects.filter(booking_intent__quote_id=subject.quote_id).first()
        return booking_number(reservation)
    return ""


DISPLAY_VERSION = "hostaway-id-display-1"
DISPLAY_MARKER = "hostaway_display_reference_version"


def short_booking_number(stay, scenario):
    if scenario == "07":
        from .morning_hostaway import booking_state
    elif scenario == "08":
        from .day_use_hostaway import booking_state
    else:
        raise ValueError("source_owner_mismatch")
    operation = booking_state(stay)
    return (
        hostaway_number(operation.get("reservation_id"))
        if operation.get("state") in {"confirmed", "cancelled"}
        else ""
    )


def stay_number(stay, scenario, payload=None):
    """Only the frozen capture's presentation marker opts a short stay into numbers."""
    if scenario not in {"07", "08"}:
        raise ValueError("source_owner_mismatch")
    payload = payload if payload is not None else getattr(stay, "_display_payload", {})
    if DISPLAY_MARKER in payload and payload[DISPLAY_MARKER] != DISPLAY_VERSION:
        raise ValueError("hostaway_display_version_unverified")
    if payload.get(DISPLAY_MARKER) == DISPLAY_VERSION:
        if scenario == "07":
            from .morning_hostaway import booking_state
        elif scenario == "08":
            from .day_use_hostaway import booking_state
        else:
            raise ValueError("source_owner_mismatch")

        operation = booking_state(stay)
        number = hostaway_number(payload.get("hostaway_reservation_id"))
        if (
            operation.get("state") not in {"confirmed", "cancelled"}
            or not number
            or number != hostaway_number(operation.get("reservation_id"))
        ):
            raise ValueError("hostaway_display_identity_unverified")
        return number
    return ("AM-" if scenario == "07" else "DU-") + str(stay.pk)[:8]
