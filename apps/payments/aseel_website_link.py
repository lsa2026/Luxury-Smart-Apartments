"""Read-only correlation from a verified website payment to its Hostaway booking."""

import hashlib
import hmac
import json
import re

from django.conf import settings
from django.db.models import Q
from django.http import JsonResponse, UnreadablePostError
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables

from apps.reservations.models import Reservation

from .models import PaymentAttempt

KEY_PATTERN = re.compile(r"[0-9a-f]{64}")
TRANSACTION_PATTERN = re.compile(r"LSA-[A-Za-z0-9_-]{8,60}")
LOOKUP_HEADER = "X-Accounting-Payment-Lookup-Key"
MAX_BODY = 256
BOOKING_RELATIONS = (
    "payment_request__reservation",
    "modification_request__reservation",
    "booking_intent__reservation",
)
BOOKING_FIELDS = ("pk", "hostaway_reservation_id", "normalized_status", "is_test")


def _reply(data, *, status=200):
    response = JsonResponse(data, status=status)
    response["Cache-Control"] = "private, no-store"
    response["Vary"] = LOOKUP_HEADER
    if status == 405:
        response["Allow"] = "POST"
    return response


def _single_field(pairs):
    if len(pairs) != 1:
        raise ValueError("Expected one field")
    return dict(pairs)


def _confirmed_reservation_id(transaction_id):
    # Read payment and all supported booking relationships in one DB snapshot.
    fields = [f"{path}__{field}" for path in BOOKING_RELATIONS for field in BOOKING_FIELDS]
    attempt = (
        PaymentAttempt.objects.filter(
            merchant_transaction_id=transaction_id,
            provider="hyperpay",
            status=PaymentAttempt.Status.SUCCEEDED,
            verified_at__isnull=False,
        )
        .filter(Q(payment_request__isnull=True) | Q(payment_request__environment="production"))
        .values("merchant_transaction_id", *fields)
        .first()
    )
    if attempt is None or attempt["merchant_transaction_id"] != transaction_id:
        return None

    bookings = {
        tuple(attempt[f"{path}__{field}"] for field in BOOKING_FIELDS)
        for path in BOOKING_RELATIONS
        if attempt[f"{path}__pk"] is not None
    }
    if len(bookings) != 1:
        return None
    _, reservation_id, status, is_test = bookings.pop()
    if status == Reservation.Status.CONFIRMED and not is_test and reservation_id:
        return reservation_id
    return None


@csrf_exempt
@sensitive_variables("token")
def lookup(request):
    request._disable_google_integrations = True
    digest = settings.ASEEL_WEBSITE_LINK_KEY_SHA256
    if not request.is_secure() or not KEY_PATTERN.fullmatch(digest):
        return _reply({"confirmed": False}, status=404)
    if request.method != "POST":
        return _reply({"confirmed": False}, status=405)

    token = request.headers.get(LOOKUP_HEADER, "")
    if not KEY_PATTERN.fullmatch(token) or not hmac.compare_digest(
        hashlib.sha256(token.encode("ascii")).hexdigest(), digest
    ):
        return _reply({"confirmed": False}, status=401)

    if request.GET or request.content_type != "application/json":
        return _reply({"confirmed": False}, status=400)
    try:
        raw = request.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            return _reply({"confirmed": False}, status=413)
        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_single_field)
    except (ValueError, UnreadablePostError):
        return _reply({"confirmed": False}, status=400)

    transaction_id = envelope.get("merchant_transaction_id") if isinstance(envelope, dict) else None
    if not isinstance(transaction_id, str) or not TRANSACTION_PATTERN.fullmatch(transaction_id):
        return _reply({"confirmed": False}, status=400)
    reservation_id = _confirmed_reservation_id(transaction_id)
    if reservation_id is None:
        return _reply({"confirmed": False})
    return _reply(
        {"transactionId": transaction_id, "confirmed": True, "reservationId": str(reservation_id)}
    )
