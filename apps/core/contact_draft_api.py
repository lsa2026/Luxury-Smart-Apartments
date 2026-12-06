"""SMA's existing bearer identity may claim/complete drafts, never send email."""

import re
import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.accounts.access import is_operations_owner
from apps.reservations.sama_booking_api import authenticated, payload, response

from .contact_translation import source_hash
from .models import ContactAIDraft


@authenticated("POST")
def claim(request):
    if payload(request, []) is None:
        return response("invalid_request", 400)
    with transaction.atomic():
        ContactAIDraft.objects.filter(
            provider="sma",
            status="processing",
            started_at__lt=timezone.now() - timedelta(minutes=5),
        ).update(status="failed")
        draft = (
            ContactAIDraft.objects.select_for_update(skip_locked=True)
            .filter(status="pending", provider="sma")
            .select_related("contact", "requested_by")
            .order_by("purpose", "created_at")
            .first()
        )
        if not draft:
            return response("empty")
        contact = draft.contact
        digest = source_hash(contact)
        if not is_operations_owner(draft.requested_by) or digest != draft.source_hash:
            draft.status = "failed"
            draft.save(update_fields=["status"])
            return response("empty")
        draft.status = "processing"
        draft.lease = uuid.uuid4()
        draft.started_at = timezone.now()
        draft.save(update_fields=["status", "lease", "started_at"])
        packet = {
            "id": str(draft.pk),
            "lease": str(draft.lease),
            "subject": contact.subject,
            "message": contact.message,
            "language": draft.language,
            "instructions": draft.instructions,
        }
        if draft.purpose == "translation" or draft.language == "auto":
            packet["purpose"] = draft.purpose
        return response("claimed", draft=packet)


@authenticated("POST", max_body_bytes=65536)
def complete(request):
    fields = ["id", "lease", "body", "status"]
    metadata = ["detected_language", "detected_language_name_ar", "translated_subject"]
    data = payload(request, fields) or payload(request, fields + metadata)
    if (
        not data
        or data["status"] not in {"ready", "failed"}
        or not isinstance(data["body"], str)
        or len(data["body"]) > 8000
        or (data["status"] == "ready" and not data["body"].strip())
    ):
        return response("invalid_request", 400)
    with transaction.atomic():
        draft = (
            ContactAIDraft.objects.select_for_update()
            .filter(pk=data["id"], lease=data["lease"], provider="sma")
            .select_related("contact", "requested_by")
            .first()
        )
        if not draft or draft.status != "processing":
            return response("stale", 409)
        digest = source_hash(draft.contact)
        if digest != draft.source_hash or not is_operations_owner(draft.requested_by):
            draft.status = "failed"
            draft.save(update_fields=["status"])
            return response("stale", 409)
        if len(data["body"]) > (8000 if draft.purpose == "translation" else 2000):
            return response("invalid_request", 400)
        if data["status"] == "ready" and (
            draft.purpose == "translation"
            or draft.language == "auto"
            or "detected_language" in data
        ):
            if (
                not isinstance(data.get("detected_language"), str)
                or not re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", data["detected_language"])
                or len(data["detected_language"]) > 35
                or not isinstance(data.get("detected_language_name_ar"), str)
                or not 1 <= len(data["detected_language_name_ar"].strip()) <= 80
                or not re.search(r"[\u0621-\u064a]", data["detected_language_name_ar"])
                or not isinstance(data.get("translated_subject"), str)
                or len(data["translated_subject"]) > 500
                or (draft.purpose == "translation" and not data["translated_subject"].strip())
                or (
                    draft.purpose == "reply" and data["detected_language"].split("-", 1)[0] == "und"
                )
            ):
                return response("invalid_request", 400)
        draft.status = data["status"]
        draft.body = data["body"].strip() if data["status"] == "ready" else ""
        if data["status"] == "ready":
            for name in metadata:
                setattr(draft, name, data.get(name, "").strip())
        draft.save(update_fields=["status", "body", *metadata])
    return response("completed")
