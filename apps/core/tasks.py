"""Contact drafting on the existing Site Celery worker, directly to Google."""

import logging
import uuid
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.accounts.access import is_operations_owner

from .contact_generation import GenerationError, generate
from .contact_translation import source_hash
from .models import ContactAIDraft

logger = logging.getLogger(__name__)


@shared_task(soft_time_limit=570, time_limit=600)
def sync_paid_purchase_source():
    if settings.ADS_BOOKING_REGISTER_ENABLED:
        from .booking_register_sync import sync_booking_register

        return sync_booking_register()
    from .paid_feed_sync import sync_site_paid_source

    return sync_site_paid_source()


@shared_task(soft_time_limit=55, time_limit=65)
def generate_contact_draft(job_id):
    if settings.CONTACT_AI_PROVIDER != "gemini":
        return "paused"
    with transaction.atomic():
        job = (
            ContactAIDraft.objects.select_for_update()
            .select_related("contact", "requested_by")
            .filter(pk=job_id, provider="gemini", status="pending")
            .first()
        )
        if job is None:
            return "unchanged"
        job.lease = uuid.uuid4()
        job.started_at = timezone.now()
        job.status = "processing"
        job.error_code = ""
        job.completed_at = None
        job.save(update_fields=["lease", "started_at", "status", "error_code", "completed_at"])
    result, error = None, ""
    try:
        if source_hash(job.contact) != job.source_hash:
            raise GenerationError("source_changed")
        if not is_operations_owner(job.requested_by):
            raise GenerationError("requester_unauthorized")
        result = generate(job)
    except GenerationError as exc:
        error = exc.code
    except Exception:
        error = "generation_failed"
    # No row lock is held across the Google request. Recheck current source/actor/lease.
    with transaction.atomic():
        current = (
            ContactAIDraft.objects.select_for_update()
            .select_related("contact", "requested_by")
            .get(pk=job.pk)
        )
        if (
            current.provider != "gemini"
            or current.lease != job.lease
            or current.status != "processing"
        ):
            return "stale"
        if source_hash(current.contact) != current.source_hash:
            error = "source_changed"
        if not is_operations_owner(current.requested_by):
            error = "requester_unauthorized"
        current.status = "failed" if error else "ready"
        current.error_code = error
        current.completed_at = timezone.now()
        current.body = "" if error else result["body"]
        fields = ["status", "error_code", "completed_at", "body"]
        if not error:
            for field in ("detected_language", "detected_language_name_ar", "translated_subject"):
                setattr(current, field, result[field])
                fields.append(field)
        current.save(update_fields=fields)
    logger.info("contact_draft_completed provider=gemini status=%s code=%s", current.status, error)
    return current.status


@shared_task
def recover_contact_drafts():
    if settings.CONTACT_AI_PROVIDER != "gemini":
        return 0
    ContactAIDraft.objects.filter(
        provider="gemini",
        status="processing",
        started_at__lt=timezone.now() - timedelta(minutes=3),
    ).update(status="failed", error_code="worker_timeout", completed_at=timezone.now())
    ids = list(
        ContactAIDraft.objects.filter(provider="gemini", status="pending")
        .order_by("created_at")
        .values_list("pk", flat=True)[:20]
    )
    for job_id in ids:
        generate_contact_draft.delay(str(job_id))
    return len(ids)
