"""Direct-mode branches on the existing source endpoints, closed by default."""

import json
from functools import wraps
from uuid import UUID

from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from apps.payments.hyperpay.exceptions import HyperPayCheckoutError

from . import direct_message_current as source
from .direct_message_auth import authenticated, response

CURRENT = "site01-direct-source-1"
RESULT = "yc20-direct-result-1"
HISTORICAL = "yc20-direct-historical-result-1"
PDF = "site01-direct-pdf-render-1"


def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate_json_key")
        value[key] = item
    return value


def read_body(request):
    if len(request.body) > 1_000_000:
        return None
    try:
        value = json.loads(request.body, object_pairs_hook=unique)
    except (ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def json_response(value, status=200):
    result = JsonResponse(value, status=status)
    result["Cache-Control"] = "private, no-store, max-age=0"
    return result


def current_mode(expected_source):
    """Dispatch before the legacy SAMA/capability auth; never accept its key."""

    def decorate(legacy_view):
        @csrf_exempt
        @wraps(legacy_view)
        def view(request, *args, **kwargs):
            data = read_body(request)
            if not data or data.get("contract_version") not in {CURRENT, PDF}:
                return legacy_view(request, *args, **kwargs)
            if expected_source == "morning07" and kwargs.get("scenario") != "07":
                return response("invalid_request", 400)
            if data["contract_version"] == PDF:
                if expected_source != "guest_manual":
                    return response("invalid_request", 400)
                return authenticated(max_body_bytes=131072)(pdf_view)(request, data)
            return authenticated()(current_view)(request, data, expected_source)

        return view

    return decorate


def pdf_view(request, data):
    from .direct_pdf_renderer import render

    try:
        value = render(data)
    except (ValidationError, ValueError, KeyError, TypeError):
        return response("direct_pdf_unavailable", 409)
    except Exception:
        return response("direct_pdf_source_unavailable", 503)
    return json_response(value)


def record_mode(kind):
    def decorate(legacy_view):
        @csrf_exempt
        @wraps(legacy_view)
        def view(request, *args, **kwargs):
            data = read_body(request)
            if not data or data.get("contract_version") not in {RESULT, HISTORICAL}:
                return legacy_view(request, *args, **kwargs)
            return authenticated(max_body_bytes=1_000_000)(record_view)(request, data, kind)

        return view

    return decorate


def record_view(request, data, kind):
    from django.core.exceptions import ObjectDoesNotExist

    from .direct_message_receipts import record_manual, record_relay

    try:
        if data.get("contract_version") == HISTORICAL:
            from .direct_message_historical import record

            business_id = record(data, manual=kind == "manual")
        else:
            value = (record_manual if kind == "manual" else record_relay)(data)
            business_id = value["business_id"]
    except (ValidationError, ValueError, KeyError, TypeError, ObjectDoesNotExist):
        return response("direct_receipt_unverified", 409)
    except Exception:
        return response("direct_receipt_unavailable", 503)
    return json_response(
        {
            "contract_version": "site01-direct-recorded-1",
            "business_id": business_id,
            "recorded": True,
        }
    )


def current_view(request, data, expected_source):
    if (
        set(data) != {"contract_version", "source", "business_id", "read_mode"}
        or data["read_mode"] not in {"current", "historical_identity"}
        or data["source"] != expected_source
    ):
        return response("invalid_request", 400)
    try:
        identifier = str(UUID(str(data["business_id"])))
    except (ValueError, TypeError, AttributeError):
        return response("invalid_request", 400)
    try:
        if data["read_mode"] == "historical_identity":
            from django.core.exceptions import ObjectDoesNotExist

            from .direct_message_historical import identity

            try:
                value = identity(expected_source, identifier)
            except (LookupError, ObjectDoesNotExist):
                return response("historical_identity_not_found", 404)
            except (ValidationError, ValueError, KeyError, TypeError):
                return response("historical_identity_unverified", 409)
        else:
            value = source.current(expected_source, identifier)
    except (ValidationError, ValueError, KeyError, TypeError, HyperPayCheckoutError):
        value = source.packet(
            expected_source,
            identifier,
            state="source_changed",
            reason="current_business_unverified",
        )
    except Exception:
        return response("direct_source_unavailable", 503)
    return json_response(value)
