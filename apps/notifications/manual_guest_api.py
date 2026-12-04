"""Existing SAMA authentication, source-owned current action and receipt import."""

import json
import uuid

from django.core import signing
from django.core.exceptions import ValidationError
from django.http import JsonResponse

from apps.notifications import manual_guest_source as source
from apps.notifications.direct_message_api import current_mode, record_mode
from apps.notifications.models import ManualGuestMessage
from apps.notifications.services.sama_invoice_source import unique
from apps.reservations.sama_booking_api import authenticated
from apps.reservations.telegram_authority import private_endpoint


def result(value, status=200):
    response = JsonResponse(value, status=status)
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


@private_endpoint
@current_mode("guest_manual")
@authenticated("POST", availability=lambda: True)
def document(request):
    request._disable_google_integrations = True
    try:
        data = json.loads(request.body, object_pairs_hook=unique)
        if not isinstance(data, dict):
            raise ValueError
        if set(data) == {"request_id", "source_capability", "read_mode"}:
            if data["read_mode"] not in {"document", "authorize"}:
                raise ValueError
            row = source.bootstrap(data["request_id"], data["source_capability"])
        elif set(data) == {"request_id", "delivery_id", "read_mode"}:
            if data["request_id"] != data["delivery_id"] or data["read_mode"] not in {
                "authorize",
                "document",
            }:
                raise ValueError
            row = ManualGuestMessage.objects.select_related("requested_by").get(
                pk=uuid.UUID(data["request_id"])
            )
        else:
            raise ValueError
        value = source.document(row)
        return result(value)
    except (
        ValueError,
        TypeError,
        KeyError,
        ValidationError,
        signing.BadSignature,
        ManualGuestMessage.DoesNotExist,
    ):
        return result({"code": "manual_source_unavailable"}, 409)


@private_endpoint
@record_mode("manual")
@authenticated("POST", availability=lambda: True)
def record(request):
    request._disable_google_integrations = True
    try:
        data = json.loads(request.body, object_pairs_hook=unique)
        if (
            not isinstance(data, dict)
            or set(data)
            != {
                "request_id",
                "delivery_id",
                "source_fingerprint",
                "receipt_capability",
            }
            or data["request_id"] != data["delivery_id"]
        ):
            raise ValueError
        row = ManualGuestMessage.objects.get(pk=uuid.UUID(data["request_id"]))
        if source.packet(row)["source_fingerprint"] != data["source_fingerprint"]:
            raise ValueError
        from .manual_guest_transport import import_receipt

        import_receipt(row.pk, data["receipt_capability"])
        row.refresh_from_db()
        return result(
            {
                "code": "admin_guest_message_status",
                "request_id": str(row.pk),
                "delivery_id": str(row.pk),
                "source_fingerprint": source.packet(row)["source_fingerprint"],
                "receipt_imported": True,
                "provider_state": row.status,
                "failure_observed": row.receipt.get("failure_observed", False),
            }
        )
    except (ValueError, TypeError, KeyError, ValidationError, ManualGuestMessage.DoesNotExist):
        return result({"code": "manual_receipt_unverified"}, 409)
