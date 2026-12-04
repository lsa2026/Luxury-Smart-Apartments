"""Source preview/confirmation and one administrative handoff to sender19."""

import base64
import hashlib
import json
import re
import uuid
from datetime import timedelta

import httpx
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.notifications import manual_guest_source as source
from apps.notifications.models import ManualGuestMessage
from apps.notifications.services.sama_invoice_source import ORIGIN, unique
from apps.reservations.website_template_selector_v2 import (
    content_digest2,
    digest2,
    manifests,
    normalize_message2,
)
from apps.reservations.website_text_access_v1 import registry

INGRESS = "/v1/automation/admin-guest-messages/"
PREVIEW_VERSION = "yc19-admin-guest-message-preview-1"
WIRE = "yc19-template-body-whitespace-1"
PREVIEW_KEYS = {
    "contract_version",
    "request_id",
    "delivery_id",
    "source_fingerprint",
    "property_evidence_ref",
    "language",
    "message",
    "content_digest",
    "body",
    "preview_ref",
    "media",
    "selection_ref",
    "wire_format_version",
}


def _read(response, limit):
    raw = bytearray()
    for chunk in response.iter_bytes():
        raw.extend(chunk)
        if len(raw) > limit:
            raise ValueError("Carrier response too large")
    return json.loads(raw, object_pairs_hook=unique)


def call(row, operation):
    from . import direct_message_client as direct
    from .direct_message_ownership import has_binding, owns

    if has_binding(row) and not owns(row, "guest_manual"):
        raise ValueError("direct_transport_owner_unverified")
    if owns(row, "guest_manual"):
        value = direct.call(
            "guest_manual", row.pk, "submit" if operation == "dispatch" else operation
        )
        return direct.preview_payload(value) if operation == "preview" else value
    from .direct_message_auth import legacy_retired

    if legacy_retired():
        raise ValidationError(
            "Legacy transport is retired; this action is retained for status only."
        )
    with httpx.Client(timeout=httpx.Timeout(35, connect=3), follow_redirects=False) as client:
        with client.stream(
            "POST",
            ORIGIN + INGRESS,
            json={
                "contract_version": source.VERSION,
                "request_id": str(row.pk),
                "source_capability": source.capability(row),
                "operation": operation,
            },
        ) as response:
            value = _read(response, 10_000_000 if operation == "preview" else 32768)
            if response.status_code != (200 if operation == "preview" else 202):
                raise ValidationError("تعذّر تجهيز الرسالة أو قبولها لدى الناقل؛ لم يُثبت إرسالها.")
    return value


def _preview_body(message, language):
    _, provider = manifests()
    pins = [*provider["snapshots"], *registry()["snapshots"]]
    found = [p for p in pins if p["name"] == message["template_ref"] and p["language"] == language]
    if len(found) != 1:
        raise ValidationError("القالب غير موجود في سجل الاعتماد الحالي.")
    pin = found[0]
    if pin["status"] != "APPROVED" or pin["components_sha256"] != message["components_sha256"]:
        raise ValidationError("تغيّر اعتماد القالب؛ أعد تجهيز الرسالة.")
    bodies = [p["text"] for p in pin["components"] if p["type"] == "BODY"]
    footers = [p["text"] for p in pin["components"] if p["type"] == "FOOTER"]
    if len(bodies) != 1:
        raise ValidationError("صيغة القالب غير معروفة.")
    values = [re.sub(r" {5,}", " ", re.sub(r"[\r\n\t]+", " ", v)) for v in message["variables"]]
    indices = {int(index) for index in re.findall(r"\{\{([1-9][0-9]*)\}\}", bodies[0])}
    if indices != set(range(1, len(values) + 1)):
        raise ValidationError("متغيرات القالب غير مطابقة.")
    body = re.sub(r"\{\{([1-9][0-9]*)\}\}", lambda m: values[int(m[1]) - 1], bodies[0])
    return "\n".join([body, *footers])


def media_bytes(media):
    if not isinstance(media, dict) or set(media) != {
        "kind",
        "media_type",
        "sha256",
        "size_bytes",
        "filename",
        "content_base64",
    }:
        raise ValidationError("المرفق غير مطابق.")
    allowed = {
        "image": ("image/png", b"\x89PNG\r\n\x1a\n", 5_000_000),
        "document": ("application/pdf", b"%PDF-", 7_000_000),
    }
    mime, header, limit = allowed.get(media["kind"], (None, b"", 0))
    if (
        media["media_type"] != mime
        or type(media["size_bytes"]) is not int
        or not 0 < media["size_bytes"] <= limit
        or not isinstance(media["filename"], str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,180}", media["filename"])
        or not isinstance(media["content_base64"], str)
        or len(media["content_base64"]) > (limit * 4 // 3 + 8)
    ):
        raise ValidationError("نوع المرفق أو حجمه غير مطابق.")
    try:
        raw = base64.b64decode(media["content_base64"], validate=True)
    except ValueError as exc:
        raise ValidationError("بيانات المرفق غير صالحة.") from exc
    if (
        len(raw) != media["size_bytes"]
        or hashlib.sha256(raw).hexdigest() != media["sha256"]
        or not raw.startswith(header)
    ):
        raise ValidationError("تغيّر ملف المرفق.")
    return raw


def checked_preview(row, value):
    from .direct_message_client import PREVIEW as DIRECT_PREVIEW
    from .direct_message_ownership import owns

    version = DIRECT_PREVIEW if owns(row, "guest_manual") else PREVIEW_VERSION
    packet = source.packet(row)
    identity = {
        "contract_version": version,
        "request_id": str(row.pk),
        "delivery_id": str(row.pk),
        "language": row.language,
        "source_fingerprint": packet["source_fingerprint"],
        "wire_format_version": WIRE,
    }
    if (
        not isinstance(value, dict)
        or set(value) != PREVIEW_KEYS
        or any(value.get(k) != v for k, v in identity.items())
    ):
        raise ValidationError("تعذّر مطابقة معاينة الناقل مع طلب المدير.")
    message = normalize_message2(value["message"], row.language)
    if (
        message["template_ref"] != packet["template_ref"]
        or value["content_digest"] != content_digest2(row.language, message)
        or value["body"] != _preview_body(message, row.language)
        or not isinstance(value["body"], str)
        or len(value["body"]) > 32768
        or not isinstance(value["property_evidence_ref"], str)
        or not 1 <= len(value["property_evidence_ref"]) <= 255
        or not isinstance(value["selection_ref"], str)
        or not 1 <= len(value["selection_ref"]) <= 255
    ):
        raise ValidationError("لم تتطابق المعاينة مع القالب ومحتواه المعتمد.")
    media = value["media"]
    descriptor = None
    if message["attachment"]:
        media_bytes(media)
        descriptor = {k: v for k, v in media.items() if k != "content_base64"}
        if any(message["attachment"].get(k) != descriptor[k] for k in descriptor):
            raise ValidationError("لا يطابق المرفق الرسالة المعتمدة.")
    elif media is not None:
        raise ValidationError("وصل مرفق غير مطلوب.")
    expected = digest2(
        [
            version,
            {k: v for k, v in packet.items() if k != "preview_ref"},
            source.authorization(row, current=False, direct=owns(row, "guest_manual")),
            value["property_evidence_ref"],
            row.language,
            message,
            value["body"],
            descriptor,
            value["selection_ref"],
            WIRE,
        ]
    )
    if value["preview_ref"] != expected:
        raise ValidationError("تغيّرت بصمة المعاينة.")
    return value


def prepare(request_id):
    row = ManualGuestMessage.objects.select_related("requested_by").get(pk=request_id)
    if not source.available(row):
        raise ValidationError("القسم قيد تهيئة الربط؛ لم تُرسل رسالة.")
    source.verify_current(row)
    try:
        value = checked_preview(row, call(row, "preview"))
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise ValidationError(
            "تعذّر التحقق من المعاينة حاليًا؛ لم تُرسل رسالة. أعد التجهيز لاحقًا."
        ) from exc
    with transaction.atomic():
        row = ManualGuestMessage.objects.select_for_update().get(pk=request_id)
        if row.status != "draft" or row.preview:
            raise ValidationError("هذه المعاينة مثبتة مسبقًا.")
        row.preview, row.status = value, "ready"
        row.save(update_fields=["preview", "status", "updated_at"])
    return row


def confirm(request_id, request):
    row = ManualGuestMessage.objects.select_related("requested_by").get(pk=request_id)
    if row.requested_by_id != request.user.pk or not source.available(row):
        raise ValidationError("طلب المدير غير متاح.")
    # No Site lock spans network traffic or a Root callback.
    source.verify_current(row)
    if source.delivery_channel(row) == "email":
        from .manual_guest_email import verify_preview

        verify_preview(row)
    with transaction.atomic():
        row = ManualGuestMessage.objects.select_for_update().get(pk=request_id)
        if row.status != "ready" or row.confirmed_at:
            return row  # Same confirmation never schedules a second handoff.
        if not row.preview or row.created_at + timedelta(minutes=15) <= timezone.now():
            raise ValidationError("انتهت المعاينة؛ جهّز رسالة جديدة.")
        row.confirmed_at, row.status = timezone.now(), "pending"
        row.save(update_fields=["confirmed_at", "status", "updated_at"])
        from .tasks import send_manual_guest_message_task

        transaction.on_commit(lambda: send_manual_guest_message_task.delay(str(row.pk)))
    return row


def deliver(request_id):
    with transaction.atomic():
        row = (
            ManualGuestMessage.objects.select_for_update()
            .select_related("requested_by")
            .get(pk=request_id)
        )
        if row.status != "pending" or not row.confirmed_at:
            return row.status
        from .direct_message_auth import legacy_retired
        from .direct_message_ownership import has_binding

        if legacy_retired() and not has_binding(row):
            return row.status  # Retain old queued action; do not adopt or claim it.
        if not source.available(row):
            row.status, row.error_code = "cancelled", "manual_dispatch_disabled"
            row.save(update_fields=["status", "error_code", "updated_at"])
            return row.status
        row.status = "forwarding"
        row.save(update_fields=["status", "updated_at"])
    try:
        source.verify_current(row)
    except Exception:
        ManualGuestMessage.objects.filter(pk=request_id, status="forwarding").update(
            status="rejected",
            error_code="manual_source_changed",
            updated_at=timezone.now(),
        )
        return "rejected"
    if source.delivery_channel(row) == "email":
        from .manual_guest_email import deliver as deliver_email

        return deliver_email(row)
    from .direct_message_ownership import owns

    if owns(row, "guest_manual"):
        try:
            from .direct_message_receipts import record_manual

            value = record_manual(call(row, "dispatch"))
            return value["state"]
        except Exception:
            ManualGuestMessage.objects.filter(pk=request_id, status="forwarding").update(
                status="unknown", error_code="direct_submit_unverified", updated_at=timezone.now()
            )
            return "unknown"
    try:
        result = call(row, "dispatch")
        if (
            not isinstance(result, dict)
            or set(result)
            != {
                "contract_version",
                "request_id",
                "delivery_id",
                "state",
                "attempts_claimed",
                "send_success",
                "dispatch_allowed",
                "transport",
            }
            or result["contract_version"] != source.VERSION
            or result["request_id"] != str(row.pk)
            or result["delivery_id"] != str(row.pk)
            or result["dispatch_allowed"] is not False
            or result["transport"] != "ycloud"
            or type(result["send_success"]) is not bool
            or type(result["attempts_claimed"]) is not int
            or result["attempts_claimed"] not in {0, 1}
            or result["state"] not in source.STATES
        ):
            raise ValueError("Administrative admission mismatch")
        state = (
            result["state"]
            if result["state"] in {"rejected", "cancelled", "expired", "unknown"}
            else "queued"
        )
        error = ""
    except Exception:
        state, error = "unknown", "manual_admission_unverified"
    # A callback may already have imported stronger proof during admission.
    ManualGuestMessage.objects.filter(pk=request_id, status="forwarding").update(
        status=state, error_code=error, updated_at=timezone.now()
    )
    return ManualGuestMessage.objects.get(pk=request_id).status


def import_receipt(request_id, capability):
    row = ManualGuestMessage.objects.get(pk=request_id)
    from .direct_message_ownership import has_binding

    if has_binding(row):
        raise ValidationError("Direct messages do not accept Root receipts")
    from .direct_message_auth import legacy_retired

    if legacy_retired():
        from .direct_message_historical import refresh as historical_refresh

        historical_refresh("guest_manual", row.pk)
        return ManualGuestMessage.objects.get(pk=row.pk)
    if source.delivery_channel(row) != "whatsapp":
        raise ValidationError("Email actions do not accept WhatsApp receipts")
    if not isinstance(capability, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,2048}", capability):
        raise ValidationError("Invalid receipt capability")
    with httpx.Client(timeout=httpx.Timeout(8, connect=2), follow_redirects=False) as client:
        with client.stream(
            "GET",
            ORIGIN + f"/v1/sama/invoices/receipts/{uuid.UUID(str(request_id))}/",
            headers={"X-LSA-Receipt-Capability": capability},
        ) as response:
            if response.status_code != 200:
                raise ValidationError("Receipt is unavailable")
            proof = _read(response, 65536)
    return record_proof(request_id, proof)


def record_proof(request_id, proof):
    with transaction.atomic():
        row = ManualGuestMessage.objects.select_for_update().get(pk=request_id)
        from .direct_message_ownership import has_binding

        if has_binding(row):
            raise ValidationError("Direct messages do not accept Root receipts")
        if source.delivery_channel(row) != "whatsapp":
            raise ValidationError("Email actions do not accept WhatsApp proofs")
        packet = source.packet(row)
        expected = {
            "contract": "sma19_admin_guest_message_receipt_v1",
            "transport": "ycloud",
            "request_id": str(row.pk),
            "delivery_id": str(row.pk),
            "booking_ref": packet["booking_ref"],
            "source_fingerprint": packet["source_fingerprint"],
            "recipient_sha256": source.recipient_digest(row),
            "language": row.language,
            "purpose": row.purpose,
            "content_digest": row.preview["content_digest"],
            "preview_ref": row.preview["preview_ref"],
            "property_evidence_ref": row.preview["property_evidence_ref"],
            "wire_format_version": WIRE,
        }
        if (
            not row.confirmed_at
            or not isinstance(proof, dict)
            or any(type(proof.get(k)) is not type(v) or proof[k] != v for k, v in expected.items())
        ):
            raise ValidationError("Receipt identity mismatch")
        checked = _checked_proof(row, proof)
        previous = row.receipt
        if previous:
            for key in ("provider_message_id", "wamid", "outbox_id", "claimed_at"):
                if previous.get(key) is not None and proof.get(key) != previous[key]:
                    raise ValidationError("Receipt physical identity changed")
            old = previous["status_timestamps"]
            combined = {
                key: max([v for v in (old[key], checked[key]) if v is not None], default=None)
                for key in checked
            }
        else:
            combined = checked
        from .invoice_receipt_history import selected

        state = selected(combined) or proof["state"]
        row.receipt = {
            **proof,
            "status_timestamps": combined,
            "send_success": any(combined[k] is not None for k in ("sent", "delivered", "read")),
            "failure_observed": combined["failed"] is not None,
            "failure_evidence_ref": proof.get("failure_evidence_ref")
            or previous.get("failure_evidence_ref"),
        }
        row.status, row.error_code = state, ""
        row.save(update_fields=["receipt", "status", "error_code", "updated_at"])
    return row


def _checked_proof(row, proof):
    required = {
        "contract",
        "transport",
        "request_id",
        "delivery_id",
        "booking_ref",
        "source_fingerprint",
        "recipient_sha256",
        "language",
        "purpose",
        "content_digest",
        "preview_ref",
        "property_evidence_ref",
        "wire_format_version",
        "outbox_id",
        "attempts_claimed",
        "claimed_at",
        "outcome",
        "state",
        "failure_observed",
        "provider_message_id",
        "wamid",
        "business_sender",
        "waba_id",
        "phone_id",
        "receipt_evidence_ref",
        "observed_at",
        "send_success",
        "status_timestamps",
        "failure_evidence_ref",
    }
    if set(proof) not in (required, required | {"accepted_at"}):
        raise ValidationError("Unexpected receipt fields")
    states = {
        "queued",
        "uploading",
        "sending",
        "accepted",
        "sent",
        "delivered",
        "read",
        "rejected",
        "unknown",
        "cancelled",
        "expired",
    }
    times = proof.get("status_timestamps")
    attempts = proof.get("attempts_claimed")
    if (
        proof.get("state") not in states
        or type(attempts) is not int
        or attempts not in {0, 1}
        or not isinstance(times, dict)
        or set(times) != {"sent", "delivered", "read", "failed"}
        or type(proof.get("send_success")) is not bool
        or type(proof.get("failure_observed")) is not bool
    ):
        raise ValidationError("Receipt state mismatch")
    lower, upper = int(row.created_at.timestamp()) - 5, int(timezone.now().timestamp()) + 5
    if any(
        v is not None and (type(v) is not int or not lower <= v <= upper) for v in times.values()
    ):
        raise ValidationError("Signed evidence time mismatch")
    success = any(times[k] is not None for k in ("sent", "delivered", "read"))
    if proof["send_success"] != success or proof["failure_observed"] != (
        times["failed"] is not None
    ):
        raise ValidationError("Signed evidence mismatch")
    observed = _receipt_time(proof["observed_at"], lower, upper)
    if not observed:
        raise ValidationError("Receipt observation missing")
    for key in ("claimed_at", "accepted_at"):
        if proof.get(key) is not None:
            _receipt_time(proof[key], lower, upper)
    if attempts == 1 and proof["claimed_at"] is None:
        raise ValidationError("Physical claim evidence missing")
    if proof["outcome"] not in {"accepted", "rejected", "unknown"}:
        raise ValidationError("Receipt outcome invalid")
    if proof["state"] in {"sent", "delivered", "read", "accepted"} and (
        proof["outcome"] != "accepted" or not proof["provider_message_id"] or attempts != 1
    ):
        raise ValidationError("Provider acceptance evidence missing")
    _, approved = manifests()
    if proof["waba_id"] != approved["waba_id"]:
        raise ValidationError("Provider account mismatch")
    if (
        not re.fullmatch(r"\+[1-9][0-9]{6,14}", proof["business_sender"] or "")
        or not isinstance(proof["phone_id"], str)
        or not proof["phone_id"]
    ):
        raise ValidationError("Provider sender missing")
    for key in ("provider_message_id", "wamid", "failure_evidence_ref"):
        if proof[key] is not None and (
            not isinstance(proof[key], str)
            or not 1 <= len(proof[key]) <= 255
            or any(ord(c) < 32 for c in proof[key])
        ):
            raise ValidationError("Provider evidence invalid")
    if (times["failed"] is not None) != (proof["failure_evidence_ref"] is not None):
        raise ValidationError("Failure evidence mismatch")
    from .invoice_receipt_history import selected

    current = selected(times)
    if (current is not None and proof["state"] != current) or (
        not current and proof["state"] in {"sent", "delivered", "read"}
    ):
        raise ValidationError("Signed state mismatch")
    if attempts == 0 and (
        any(v is not None for v in times.values())
        or any(
            proof.get(k) is not None
            for k in ("claimed_at", "provider_message_id", "wamid", "accepted_at")
        )
    ):
        raise ValidationError("Unclaimed receipt mismatch")
    for key in ("receipt_evidence_ref", "outbox_id"):
        if not isinstance(proof.get(key), str) or not 1 <= len(proof[key]) <= 255:
            raise ValidationError("Receipt evidence missing")
    return times


def _receipt_time(value, lower, upper):
    if not isinstance(value, str) or len(value) > 64:
        raise ValidationError("Receipt time invalid")
    parsed = parse_datetime(value)
    if parsed is None or timezone.is_naive(parsed) or not lower <= parsed.timestamp() <= upper:
        raise ValidationError("Receipt time outside observation window")
    return parsed


def _refresh(request_id):
    from .direct_message_ownership import owns

    row = ManualGuestMessage.objects.get(pk=request_id)
    if (
        owns(row, "guest_manual")
        and source.delivery_channel(row) == "whatsapp"
        and row.confirmed_at
    ):
        from .direct_message_receipts import record_manual

        record_manual(call(row, "status"))
    elif source.delivery_channel(row) == "whatsapp" and row.confirmed_at:
        from .direct_message_auth import legacy_retired

        if legacy_retired():
            from .direct_message_historical import refresh as historical_refresh

            historical_refresh("guest_manual", row.pk)
    # Receipt worker callbacks import authenticated proofs independently. This
    # button reloads their durable result; it never performs another dispatch.
    return ManualGuestMessage.objects.get(pk=request_id)


def refresh(request_id):
    try:
        return _refresh(request_id)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise ValidationError(
            "تعذّر التحقق من حالة الإرسال الآن. لم نُعد إرسال الرسالة؛ راجع الحالة لاحقًا."
        ) from exc
