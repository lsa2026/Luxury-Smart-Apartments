"""Dedicated disabled-by-default, read-only HTTPS CSV; no DB-network exposure."""

import base64
import binascii
import csv
import hashlib
import hmac
import io
import re
from datetime import timedelta

from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone

from .paid_feed_models import CONTROL_KEY, PaidPurchaseControl

COLUMNS = (
    "Order_ID",
    "Conversion_Time",
    "Value",
    "Currency",
    "Email",
    "Phone",
    "Ad_User_Data",
    "Ad_Personalisation",
)
USERNAME = "google-paid-source"


def _response(body="", *, status=200, csv_file=False):
    response = HttpResponse(
        body,
        status=status,
        content_type="text/csv; charset=utf-8" if csv_file else "text/plain; charset=utf-8",
    )
    response["Cache-Control"] = "private, no-store"
    response["Vary"] = "Authorization"
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    response["Referrer-Policy"] = "no-referrer"
    if csv_file:
        response["Content-Disposition"] = 'attachment; filename="paid-purchases.csv"'
    if status == 401:
        response["WWW-Authenticate"] = 'Basic realm="Paid purchase source", charset="UTF-8"'
    return response


def paid_purchase_csv(request):
    request._disable_google_integrations = True
    expected = settings.ADS_PAID_SOURCE_PASSWORD_SHA256
    if not settings.ADS_PAID_SOURCE_EXPORT_ENABLED or not re.fullmatch(r"[0-9a-f]{64}", expected):
        return _response(status=404)
    if not request.is_secure():
        return _response(status=404)
    if request.method not in {"GET", "HEAD"}:
        return _response(status=405)
    authorization = request.headers.get("Authorization", "")
    try:
        scheme, encoded = authorization.split(" ", 1)
        if scheme.lower() != "basic" or len(encoded) > 2048:
            raise ValueError
        user, password = base64.b64decode(encoded, validate=True).decode("utf-8").split(":", 1)
        valid = (
            hmac.compare_digest(user.encode(), USERNAME.encode())
            and 32 <= len(password) <= 512
            and hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(), expected)
        )
    except (ValueError, UnicodeError, binascii.Error):
        valid = False
    if not valid:
        return _response(status=401)
    if request.GET:
        return _response(status=400)
    control = (
        PaidPurchaseControl.objects.select_related("current_batch").filter(pk=CONTROL_KEY).first()
    )
    now = timezone.now()
    if (
        not control
        or not control.export_enabled
        or not control.activation_start_at
        or not control.data_use_authority_ref
        or not control.current_batch
        or not timezone.is_aware(control.activation_start_at)
        or not now - timedelta(hours=24) <= control.current_batch.observed_at <= now
        or control.last_error_code
    ):
        return _response("source_unavailable", status=503)
    rows = (
        control.current_batch.candidates.filter(
            record_state="purchase",
            financial_verified=True,
            conversion_time__gte=control.activation_start_at,
            conversion_value__gt=0,
            ad_user_data="granted",
        )
        .exclude(ad_user_data="denied")
        .order_by("source_record_id")
    )
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(COLUMNS)
    for row in rows:
        # Unknown remains unspecified. Never manufacture a granted consent from
        # the owner's transfer authorization or an older browser cookie.
        consent = row.ad_user_data.upper() if row.ad_user_data != "unknown" else ""
        writer.writerow(
            (
                row.order_id,
                row.conversion_time.isoformat(sep=" "),
                format(row.conversion_value, "f"),
                row.currency_code,
                row.email_sha256,
                row.phone_sha256,
                consent,
                row.ad_personalisation.upper() if row.ad_personalisation != "unknown" else "",
            )
        )
    response = _response(output.getvalue(), csv_file=True)
    response["Content-Length"] = str(len(response.content))
    if request.method == "HEAD":
        response.content = b""
    return response
