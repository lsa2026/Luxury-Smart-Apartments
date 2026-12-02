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
        return booking_number(getattr(subject, "reservation", None))
    if isinstance(subject, ManualBookingDraft):
        if not subject.quote_id:
            return ""
        reservation = Reservation.objects.filter(booking_intent__quote_id=subject.quote_id).first()
        return booking_number(reservation)
    return ""
