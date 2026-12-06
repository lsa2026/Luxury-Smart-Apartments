"""Owner-visible translations cached against the original message, draft only."""

import hashlib

from django.http import JsonResponse

from .contact_jobs import enqueue, new_provider, state_message
from .models import ContactAIDraft


def source_hash(contact):
    return hashlib.sha256((contact.subject + "\n" + contact.message).encode()).hexdigest()


def translations_for(contacts, owner):
    contacts = list(contacts)
    existing = {
        (job.contact_id, job.source_hash): job
        for job in ContactAIDraft.objects.filter(contact__in=contacts, purpose="translation")
    }
    result = {}
    for contact in contacts:
        digest = source_hash(contact)
        job = existing.get((contact.pk, digest))
        if job is None:
            job, _ = ContactAIDraft.objects.get_or_create(
                contact=contact,
                source_hash=digest,
                purpose="translation",
                defaults={"requested_by": owner, "language": "ar", "provider": new_provider()},
            )
            enqueue(job)
        job.state_message = state_message(job)
        result[contact.pk] = job
    return result


def translation_response(jobs, reply=None):
    response = JsonResponse(
        {
            "translations": [
                {
                    "contact_id": job.contact_id,
                    "status": job.status,
                    "status_message": state_message(job),
                    "body": job.body if job.status == "ready" else "",
                    "subject": job.translated_subject if job.status == "ready" else "",
                    "language_name_ar": job.detected_language_name_ar
                    if job.status == "ready"
                    else "",
                }
                for job in jobs.values()
            ],
            "draft": (
                {
                    "id": str(reply.pk),
                    "status": reply.status,
                    "status_message": state_message(reply),
                    "body": reply.body if reply.status == "ready" else "",
                    "language": reply.detected_language,
                    "language_name_ar": reply.detected_language_name_ar,
                }
                if reply
                else None
            ),
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response
