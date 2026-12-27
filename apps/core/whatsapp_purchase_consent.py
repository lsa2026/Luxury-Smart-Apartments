"""Authenticated, current Site authorization evaluated during the connector's read."""

import base64
import binascii
import hashlib
import hmac
import json
import re
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods

from apps.reservations.models import HostawayReservationOperation

from .whatsapp_admin_purchase import admin_purchase

HEADER = "X-LSA-Ads-Consent-Signature"
REQUEST_HEADER = "X-LSA-Ads-Consent-Request"
RESPONSE_HEADER = "X-LSA-Ads-Consent-Response"
REQUEST_DOMAIN = b"lsa01.whatsapp.google.consent.request.v1\n"
RESPONSE_DOMAIN = b"lsa01.whatsapp.google.consent.response.v1\n"
MAX_KEYS = 20
MAX_BODY = 1800
MAX_HEADER = 2400
CLOCK_TOLERANCE = timedelta(seconds=30)
READ_BUDGET = timedelta(seconds=2)
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX64 = re.compile(r"[0-9a-f]{64}")
BASE64URL = re.compile(r"[A-Za-z0-9_-]+")


def _json(data, *, status=200):
    response = JsonResponse(
        data, status=status, json_dumps_params={"sort_keys": True, "separators": (",", ":")}
    )
    response["Cache-Control"] = "no-store, private"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _stamp(value):
    try:
        stamp = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return stamp if stamp and stamp.utcoffset() == timedelta(0) else None


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


@sensitive_variables()
def sign(key, domain, body):
    return hmac.new(key, domain + body, hashlib.sha256).hexdigest()


def encode_packet(body):
    return base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")


def _decode_packet(value):
    if not 0 < len(value) <= MAX_HEADER or not BASE64URL.fullmatch(value):
        return None
    try:
        body = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        return None
    return body if 0 < len(body) <= MAX_BODY and encode_packet(body) == value else None


def _packet(body, now):
    try:
        packet = json.loads(body, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(packet, dict)
        or set(packet) != {"v", "nonce", "sent_at", "keys"}
        or type(packet["v"]) is not int
        or packet["v"] != 1
        or not isinstance(packet["nonce"], str)
        or not HEX32.fullmatch(packet["nonce"])
        or not isinstance(packet["keys"], list)
        or not 0 < len(packet["keys"]) <= MAX_KEYS
        or any(not isinstance(k, str) or not HEX64.fullmatch(k) for k in packet["keys"])
        or packet["keys"] != sorted(set(packet["keys"]))
    ):
        return None
    sent = _stamp(packet["sent_at"])
    if sent is None or abs(now - sent) > CLOCK_TOLERANCE:
        return None
    return packet


@sensitive_variables()
def _allowed(keys, starts_at):
    operations = HostawayReservationOperation.objects.filter(
        operation_type=HostawayReservationOperation.OperationType.CREATE_RESERVATION,
        status=HostawayReservationOperation.Status.SUCCEEDED,
        ads_context__identity__site_alias__in=keys,
    ).select_related("reservation__property", "reservation__booking_intent__quote")
    by_key = {}
    ambiguous = set()
    bounded = list(operations[: 2 * MAX_KEYS + 1])
    if len(bounded) > 2 * MAX_KEYS:
        return []
    for operation in bounded:
        key = operation.ads_context["identity"]["site_alias"]
        if key in by_key:
            ambiguous.add(key)
        by_key[key] = operation
    allowed = []
    for key in keys:
        operation = by_key.get(key)
        if (
            operation is None
            or key in ambiguous
            or not operation.hostaway_reservation_id
            or operation.hostaway_reservation_id != operation.reservation.hostaway_reservation_id
        ):
            continue
        try:
            evidence = admin_purchase(operation.reservation, starts_at=starts_at)
        except ValueError:
            continue
        if evidence and evidence.site_alias == key:
            allowed.append(key)
    return allowed


@csrf_exempt
@require_http_methods(["HEAD"])
@sensitive_variables()
def current_consent(request):
    request._disable_google_integrations = True
    secret = settings.ADS_WHATSAPP_PURCHASE_CONSENT_KEY
    starts_at = _stamp(settings.ADS_WHATSAPP_PURCHASE_EXPORT_FROM)
    if not HEX64.fullmatch(secret) or starts_at is None:
        return _json({"state": "unavailable"}, status=503)
    if request.GET:
        return _json({"state": "invalid"}, status=400)
    try:
        declared_length = int(request.META.get("CONTENT_LENGTH", "0"))
    except ValueError:
        return _json({"state": "invalid"}, status=400)
    if declared_length or request.META.get("HTTP_TRANSFER_ENCODING"):
        return _json({"state": "invalid"}, status=400)
    body = _decode_packet(request.headers.get(REQUEST_HEADER, ""))
    if not body:
        return _json({"state": "invalid"}, status=400)
    key = bytes.fromhex(secret)
    signature = request.headers.get(HEADER, "")
    if not HEX64.fullmatch(signature) or not hmac.compare_digest(
        signature, sign(key, REQUEST_DOMAIN, body)
    ):
        return _json({"state": "denied"}, status=403)
    now = timezone.now()
    packet = _packet(body, now)
    if packet is None:
        return _json({"state": "invalid"}, status=400)
    try:
        # Prove the authenticated read with a signed empty response before
        # either the receiver or real Purchase delivery is enabled.
        allowed = (
            _allowed(packet["keys"], starts_at)
            if settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED
            else []
        )
    except DatabaseError:
        return _json({"state": "unavailable"}, status=503)
    checked_at = timezone.now()
    if checked_at - now > READ_BUDGET:
        return _json({"state": "unavailable"}, status=503)
    encoded_response = _json(
        {
            "v": 1,
            "nonce": packet["nonce"],
            "checked_at": checked_at.isoformat(),
            "allowed": allowed,
        }
    )
    response = HttpResponse(status=200)
    for header in ("Cache-Control", "Referrer-Policy", "X-Robots-Tag"):
        response[header] = encoded_response[header]
    response[RESPONSE_HEADER] = encode_packet(encoded_response.content)
    response[HEADER] = sign(key, RESPONSE_DOMAIN, encoded_response.content)
    return response
