"""Read-only delivery detail; payment status and message delivery stay separate."""

from django.core.exceptions import ObjectDoesNotExist

LABELS = {
    "pending": "بانتظار معالجة الرسالة عبر YCloud",
    "forwarding": "جارٍ التحقق من الرسالة قبل الإرسال عبر YCloud",
    "accepted": "رُبطت الرسالة بناقل YCloud؛ بانتظار نتيجة الإرسال الموثقة",
    "uncertain": "تعذّر حسم التحقق أو الإرسال؛ راجع سجل التسليم قبل إعادة المحاولة",
    "held": "توقفت الرسالة للتحقق؛ تحتاج مراجعة سجل التسليم",
    "stale": "لم تعد الرسالة تطابق حالة الحجز أو طلب الدفع الحالي",
}


def deliveries(payment_request):
    if payment_request is None:
        return []
    rows = list(payment_request.deliveries.select_related("ycloud_relay").all())
    for item in rows:
        item.transport_note = ""
        item.transport_checked_at = None
        if item.status not in {"queued", "ycloud"}:
            continue
        try:
            relay = item.ycloud_relay
        except ObjectDoesNotExist:
            continue
        item.transport_note = LABELS.get(relay.state, "تحتاج نتيجة نقل الرسالة إلى مراجعة")
        if relay.reason == "ack_unverified":
            item.transport_note = "تعذّر تأكيد التحقق قبل الإرسال؛ لم تثبت نتيجة إرسال موثقة"
        item.transport_checked_at = relay.updated_at
    return rows
