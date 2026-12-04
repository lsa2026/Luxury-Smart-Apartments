"""One confirmed manual email through the existing branded SMTP service."""

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.notifications.models import EmailDelivery, ManualGuestMessage
from apps.notifications.services.email import EmailMessageRequest, build_guest_email, recipient_hmac
from apps.reservations.security import mask_email


def build_message(row):
    from .manual_guest_transport import media_bytes

    destination = row.source_snapshot["manual_destination"]
    subject = {
        "ar": "رسالة بخصوص إقامتك — Luxury Living",
        "en": "A message about your stay — Luxury Living",
        "fr": "Un message concernant votre séjour — Luxury Living",
    }[row.language]
    message = build_guest_email(
        EmailMessageRequest(
            recipient=destination["email"],
            subject=subject,
            template_name="manual_guest_message",
            language=row.language,
            context={"heading": subject, "message": row.preview["body"]},
        )
    )
    media = row.preview.get("media")
    if media:
        message.attach(media["filename"], media_bytes(media), media["media_type"])
    return message


def verify_preview(row):
    from .manual_guest_transport import call, checked_preview

    try:
        current = checked_preview(row, call(row, "preview"))
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise ValidationError("تعذّر تحديث المعاينة حاليًا؛ لم تُرسل رسالة.") from exc
    if current["preview_ref"] != row.preview["preview_ref"]:
        raise ValidationError("تغيّر محتوى القالب أو الشقة؛ جهّز معاينة جديدة قبل الإرسال.")


def deliver(row):
    """The caller has already durably changed pending to forwarding once."""
    if not settings.EMAIL_DELIVERY_ENABLED:
        ManualGuestMessage.objects.filter(pk=row.pk, status="forwarding").update(
            status="rejected", error_code="email_delivery_disabled", updated_at=timezone.now()
        )
        return "rejected"
    try:
        verify_preview(row)
        message = build_message(row)
    except Exception:
        ManualGuestMessage.objects.filter(pk=row.pk, status="forwarding").update(
            status="rejected", error_code="manual_email_preview_changed", updated_at=timezone.now()
        )
        return "rejected"
    email = row.source_snapshot["manual_destination"]["email"]
    with transaction.atomic():
        # The unique action fence is committed before contacting SMTP. Generic
        # email workers explicitly exclude this owner, including failed rows.
        delivery, created = EmailDelivery.objects.get_or_create(
            idempotency_key="manual-guest-email:" + str(row.pk),
            defaults={
                "message_type": "manual_guest_message",
                "recipient_hash": recipient_hmac(email),
                "recipient_masked": mask_email(email),
                "recipient_source": "manual_guest_message",
                "recipient_reference": str(row.pk),
                "language": row.language,
                "subject": message.subject,
                "template_name": "manual_guest_message",
                "status": EmailDelivery.Status.SENDING,
                "provider": "django",
                "attempt_count": 1,
                "queued_at": timezone.now(),
            },
        )
        if not created:
            return ManualGuestMessage.objects.get(pk=row.pk).status
    try:
        accepted = message.send(fail_silently=False) == 1
    except Exception:
        accepted = False  # SMTP acceptance may precede a lost response.
    now = timezone.now()
    state = "accepted" if accepted else "unknown"
    with transaction.atomic():
        EmailDelivery.objects.filter(pk=delivery.pk).update(
            status=EmailDelivery.Status.SENT if accepted else EmailDelivery.Status.FAILED,
            sent_at=now if accepted else None,
            failed_at=None if accepted else now,
            last_error_code="" if accepted else "manual_email_outcome_unknown",
            updated_at=now,
        )
        ManualGuestMessage.objects.filter(pk=row.pk, status="forwarding").update(
            status=state,
            error_code="" if accepted else "manual_email_outcome_unknown",
            receipt={
                **(
                    {"direct_transport": row.receipt["direct_transport"]}
                    if "direct_transport" in row.receipt
                    else {}
                ),
                "transport": "email",
                "email_delivery_id": str(delivery.pk),
                "attempts_claimed": 1,
                "state": state,
                "observed_at": now.isoformat(),
            },
            updated_at=now,
        )
    return state
