"""Queue references only; generation and persisted results stay on the Site."""

import logging

from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)


def new_provider():
    return "gemini" if settings.CONTACT_AI_PROVIDER == "gemini" else "sma"


def enqueue(job):
    if job.provider != "gemini" or job.status != "pending":
        return

    def publish():
        from .tasks import generate_contact_draft

        try:
            generate_contact_draft.delay(str(job.pk))
        except Exception:
            # The existing beat recovers durable pending work. Never log payload/key.
            logger.warning("contact_draft_queue_unavailable")

    transaction.on_commit(publish)


def state_message(job):
    if job.status == "pending":
        return "الطلب في قائمة الانتظار، ولم تبدأ معالجته بعد."
    if job.status == "processing":
        return "جارٍ تجهيز الترجمة…" if job.purpose == "translation" else "جارٍ تجهيز الرد…"
    if job.status == "ready":
        return "الترجمة جاهزة." if job.purpose == "translation" else "المسودة جاهزة للمراجعة."
    return {
        "rate_limited": "بلغت الخدمة حد الطلبات مؤقتًا؛ يمكنك إعادة المحاولة لاحقًا.",
        "model_timeout": "انتهت مهلة المعالجة؛ يمكنك إعادة المحاولة.",
        "worker_timeout": "توقفت المعالجة قبل اكتمالها؛ يمكنك إعادة المحاولة.",
        "not_configured": "خدمة الترجمة والرد غير جاهزة حاليًا؛ لم يُرسل أي رد.",
        "provider_authorization": "تعذر اتصال الخدمة بحساب Google؛ يلزم مراجعة الإعدادات.",
        "source_changed": "تغيّر نص الرسالة؛ أعد طلب المعالجة للنص الحالي.",
    }.get(job.error_code, "تعذر تجهيز النتيجة؛ يمكنك إعادة المحاولة أو كتابة الرد يدويًا.")
