"""Owner-visible Arabic translations through the existing draft-only SMA queue."""

import hashlib

from django.http import JsonResponse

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
                defaults={"requested_by": owner, "language": "ar"},
            )
        result[contact.pk] = job
    return result


def translation_response(jobs):
    response = JsonResponse(
        {
            "translations": [
                {
                    "contact_id": job.contact_id,
                    "status": job.status,
                    "body": job.body if job.status == "ready" else "",
                    "subject": job.translated_subject if job.status == "ready" else "",
                    "language_name_ar": job.detected_language_name_ar
                    if job.status == "ready"
                    else "",
                }
                for job in jobs.values()
            ]
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response
