"""Dedicated Site/n8n message credential; never accepts the SAMA key."""

import re
from functools import wraps

from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables


def configured():
    value = getattr(settings, "N8N_WEBSITE_MESSAGE_KEY", "")
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def enabled():
    if not configured() or getattr(settings, "N8N_WEBSITE_MESSAGES_ENABLED", False) is not True:
        return False
    raw = getattr(settings, "N8N_WEBSITE_MESSAGES_CUTOVER_AT", "")
    if raw == "":
        return True
    try:
        at = parse_datetime(raw)
        return bool(at and timezone.is_aware(at) and timezone.now() >= at)
    except (ValueError, TypeError):
        return False


def legacy_retired():
    """The applied production barrier survives producer pause/key removal.

    Old rows retain their owner and evidence, but cannot start another Root
    operation after cutover. Historical status uses the n8n read-only bridge.
    """
    raw = getattr(settings, "N8N_WEBSITE_MESSAGES_CUTOVER_AT", "")
    try:
        at = parse_datetime(raw) if raw else None
        return bool(at and timezone.is_aware(at) and timezone.now() >= at)
    except (ValueError, TypeError):
        return False


def new_rows_are_direct():
    """Assign newly inserted rows during a pause; this grants no SEND."""
    return enabled() or legacy_retired()


def response(code, status):
    result = JsonResponse({"code": code}, status=status)
    result["Cache-Control"] = "private, no-store, max-age=0"
    return result


def authenticated(method="POST", *, max_body_bytes=65536):
    """Authentication only. A current business/actor decision remains mandatory.

    Historical status/receipt access is independent of the producer enable flag.
    The existing endpoint's direct-mode branch applies this decorator; this does
    not add a new endpoint or extend loyalty/SAMA credentials.
    """

    def decorate(view):
        @csrf_exempt
        @wraps(view)
        @sensitive_variables()
        def secured(request, *args, **kwargs):
            if not configured():
                return response("direct_message_unconfigured", 503)
            if not request.is_secure():
                return response("https_required", 403)
            supplied = request.headers.get("Authorization", "")
            expected = "Bearer " + settings.N8N_WEBSITE_MESSAGE_KEY
            if not isinstance(supplied, str) or not constant_time_compare(supplied, expected):
                return response("unauthorized", 401)
            if request.method != method:
                return response("method_not_allowed", 405)
            if request.GET or (
                method == "POST"
                and (
                    request.content_type != "application/json" or len(request.body) > max_body_bytes
                )
            ):
                return response("invalid_request", 400)
            request._disable_google_integrations = True
            return view(request, *args, **kwargs)

        return secured

    return decorate
