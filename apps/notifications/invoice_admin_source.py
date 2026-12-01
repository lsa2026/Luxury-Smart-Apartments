"""Source-owned administrative invoice action; only sender19 sends to YCloud."""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import timedelta

import httpx
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from apps.accounts.access import (
    MANAGER_SESSION_KEY,
    has_operations_access,
    is_operations_owner,
    normalize_email,
)
from apps.accounts.models import OperationsManager
from apps.notifications.models import GuestInvoice, GuestInvoiceDelivery, SamaInvoiceDispatch
from apps.notifications.services import sama_invoice_source as source

VERSION = "site01-admin-invoice-action-1"
AUTHORIZATION = "site01_admin_invoice_authorization_v1"
INGRESS = "yc19-admin-invoice-dispatch-1"
SALT = "notifications.admin-invoice-read.v1"


def enabled():
    return bool(getattr(settings, "ADMIN_INVOICE_YCLOUD_ENABLED", False))


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def actor_ref(actor):
    return salted_hmac(
        "notifications.admin-invoice-actor.v1",
        f"{actor.pk}:{normalize_email(actor.email)}",
        algorithm="sha256",
    ).hexdigest()


@dataclass(frozen=True)
class ActionAuthority:
    actor_id: int
    actor_role: str
    actor_ref: str
    grant_id: int | None
    grant_version: int | None


def action_authority(request):
    if not has_operations_access(request):
        raise ValidationError("لا تملك صلاحية إرسال الفاتورة.")
    owner = is_operations_owner(request.user)
    grant = {} if owner else request.session[MANAGER_SESSION_KEY]
    return ActionAuthority(
        request.user.pk,
        "owner" if owner else "delegated",
        actor_ref(request.user),
        grant.get("grant_id"),
        grant.get("version"),
    )


def current_actor(delivery, action):
    actor = delivery.requested_by
    if (
        not actor.is_active
        or action.get("actor_id") != actor.pk
        or not constant_time_compare(action.get("actor_ref", ""), actor_ref(actor))
    ):
        return False
    if action.get("actor_role") == "owner":
        return is_operations_owner(actor)
    return bool(
        action.get("actor_role") == "delegated"
        and OperationsManager.objects.filter(
            pk=action.get("grant_id"),
            email=normalize_email(actor.email),
            access_version=action.get("grant_version"),
            is_enabled=True,
        ).exists()
    )


def queue(*, invoice, recipient, actor, authority):
    if not enabled():
        raise ValidationError(
            "إرسال فواتير واتساب عبر YCloud غير متاح حاليًا؛ يمكنك تنزيل الفاتورة."
        )
    if not isinstance(authority, ActionAuthority) or authority.actor_id != actor.pk:
        raise ValidationError("يلزم طلب إرسال إداري موثق من الصفحة الحالية.")
    if not re.fullmatch(r"\+[1-9][0-9]{6,14}", recipient):
        raise ValidationError("راجع رقم المستلم الدولي.")
    with transaction.atomic():
        invoice = GuestInvoice.objects.select_for_update().get(pk=invoice.pk)
        previous = (
            GuestInvoiceDelivery.objects.select_for_update()
            .filter(
                invoice=invoice,
                channel="whatsapp",
                recipient=recipient,
            )
            .first()
        )
        if previous:
            if previous.status == "failed":
                raise ValidationError(
                    "تعذّر الإرسال السابق؛ يلزم مراجعة إيصال الناقل قبل إعادة المحاولة. "
                    "لم يُصفّر الطلب أو يُعد إرساله.",
                    code="invoice_retry_requires_review",
                )
            binding = SamaInvoiceDispatch.objects.filter(delivery=previous).first()
            if (
                binding
                and binding.admin_action.get("admission_state") == "pending"
                and previous.status == "queued"
                and previous.attempt_count == 0
            ):
                authorization(binding)
                from apps.notifications.services.invoices import dispatch_invoice_delivery

                transaction.on_commit(lambda: dispatch_invoice_delivery(str(previous.pk)))
            return previous  # Never adopt/re-authorize a historical or uncertain row.
        if not invoice.issued_at or not invoice.pdf_content:
            raise ValidationError("أصدر الفاتورة أولًا.")
        delivery = GuestInvoiceDelivery.objects.create(
            invoice=invoice,
            channel="whatsapp",
            recipient=recipient,
            requested_by=actor,
            presentation=invoice.presentations.first(),
        )
        now = timezone.now()
        action = {
            "contract_version": VERSION,
            "action_id": str(uuid.uuid4()),
            "actor_id": authority.actor_id,
            "actor_role": authority.actor_role,
            "actor_ref": authority.actor_ref,
            "grant_id": authority.grant_id,
            "grant_version": authority.grant_version,
            "authorized_at": source.iso(now),
            "admission_state": "pending",
        }
        if not current_actor(delivery, action):
            raise ValidationError("تغيّرت صلاحية طلب الإرسال؛ أعد فتح الصفحة.")
        content = source.pdf(delivery)
        if not content.startswith(b"%PDF-") or not 0 < len(content) <= source.MAX_PDF:
            raise ValidationError("ملف الفاتورة المعتمد غير متاح.")
        row = SamaInvoiceDispatch(
            delivery=delivery,
            request_id=uuid.uuid4(),
            pdf_sha256=source.sha(content),
            pdf_bytes=len(content),
            pdf_filename=source.invoice_filename(invoice),
            recipient_sha256=source.sha(recipient),
            language=invoice.language,
            caption=source.MESSAGES[invoice.language][1],
            caption_sha256=source.sha(source.MESSAGES[invoice.language][1]),
            not_before=now,
            expires_at=now + timedelta(minutes=15),
            admin_action=action,
        )
        row.source_fingerprint = source.fingerprint(row)
        row.save(force_insert=True)
        from apps.notifications.services.invoices import dispatch_invoice_delivery

        transaction.on_commit(lambda: dispatch_invoice_delivery(str(delivery.pk)))
    return delivery


def authorization(row, *, current=True):
    action = row.admin_action
    if not isinstance(action, dict) or action.get("contract_version") != VERSION:
        raise ValidationError("Administrative source unavailable")
    at = parse_datetime(action.get("authorized_at", ""))
    if (
        not at
        or timezone.is_naive(at)
        or at != row.not_before
        or not at <= timezone.now()
        or row.expires_at - at > timedelta(minutes=15)
        or row.expires_at <= at
        or current
        and (
            not enabled()
            or not current_actor(row.delivery, action)
            or not row.not_before <= timezone.now() < row.expires_at
        )
    ):
        raise ValidationError("Administrative action is not current")
    value = {
        "contract_version": AUTHORIZATION,
        "request_id": str(row.request_id),
        "source_fingerprint": row.source_fingerprint,
        "action_id": action["action_id"],
        "actor_ref": action["actor_ref"],
        "actor_role": action["actor_role"],
        "authorized_at": source.iso(at),
        "expires_at": source.iso(row.expires_at),
    }
    value["source_evidence_ref"] = digest(value)
    return value


def validate_binding(row, phone, delivery_id=None):
    if (
        not row.admin_action
        or row.delivery.channel != "whatsapp"
        or row.delivery.recipient != phone
        or delivery_id is not None
        and str(row.delivery_id) != delivery_id
        or source.sha(phone) != row.recipient_sha256
        or source.fingerprint(row) != row.source_fingerprint
    ):
        raise ValidationError("Administrative invoice scope mismatch")
    authorization(row, current=False)  # Historical receipt import survives pause/revocation.
    return row


@sensitive_variables()
def read_capability(row):
    value = authorization(row)
    return signing.dumps(
        {
            "request_id": str(row.request_id),
            "delivery_id": str(row.delivery_id),
            "source_fingerprint": row.source_fingerprint,
            "source_evidence_ref": value["source_evidence_ref"],
        },
        salt=SALT,
        compress=True,
    )


@sensitive_variables()
def bootstrap(request_id, capability):
    if not isinstance(capability, str) or len(capability) > 2048:
        raise ValidationError("Administrative source capability required")
    claims = signing.loads(capability, salt=SALT, max_age=120)
    row = SamaInvoiceDispatch.objects.select_related(
        "delivery__invoice",
        "delivery__presentation",
        "delivery__requested_by",
    ).get(request_id=uuid.UUID(request_id))
    value = authorization(row)
    if claims != {
        "request_id": str(row.request_id),
        "delivery_id": str(row.delivery_id),
        "source_fingerprint": row.source_fingerprint,
        "source_evidence_ref": value["source_evidence_ref"],
    } or row.admin_action.get("admission_state") not in {"forwarding", "bound"}:
        raise ValidationError("Administrative source scope mismatch")
    return row


def document(row, *, authorize_only=False):
    value = authorization(row)
    invoice = row.delivery.invoice
    content = source.pdf(row.delivery)
    if (
        not invoice.issued_at
        or invoice.language != row.language
        or not content.startswith(b"%PDF-")
        or len(content) != row.pdf_bytes
        or source.sha(content) != row.pdf_sha256
        or source.sha(row.caption) != row.caption_sha256
    ):
        raise ValidationError("Administrative invoice document changed")
    result = {
        "contract": source.CONTRACT,
        **source.projection(row),
        "recipient_e164": row.delivery.recipient,
        "admin_authorization": value,
    }
    if not authorize_only:
        import base64

        result["pdf_base64"] = base64.b64encode(content).decode("ascii")
    return result


@sensitive_variables()
def deliver(delivery_id):
    if not enabled():
        return "queued"
    with transaction.atomic():
        row = (
            SamaInvoiceDispatch.objects.select_for_update(of=("self",))
            .select_related(
                "delivery__invoice",
                "delivery__presentation",
                "delivery__requested_by",
            )
            .get(delivery_id=delivery_id)
        )
        if row.admin_action.get("admission_state") != "pending":
            return row.delivery.status
        try:
            authorization(row)
        except ValidationError:
            row.admin_action = {**row.admin_action, "admission_state": "closed"}
            row.save(update_fields=["admin_action"])
            GuestInvoiceDelivery.objects.filter(pk=delivery_id, status="queued").update(
                status="failed",
                error_code="invoice_authorization_unavailable",
            )
            return "failed"
        row.admin_action = {**row.admin_action, "admission_state": "forwarding"}
        row.save(update_fields=["admin_action"])
        token = read_capability(row)
    try:
        with httpx.Client(timeout=httpx.Timeout(35, connect=3), follow_redirects=False) as client:
            with client.stream(
                "POST",
                source.ORIGIN + "/v1/sama/invoices/admin-dispatch/",
                json={
                    "contract_version": INGRESS,
                    "request_id": str(row.request_id),
                    "source_capability": token,
                },
            ) as response:
                status = response.status_code
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 32768:
                        raise ValueError("Administrative intake response too large")
        result = json.loads(raw, object_pairs_hook=source.unique)
        if (
            status != 202
            or not isinstance(result, dict)
            or set(result)
            != {
                "contract_version",
                "request_id",
                "delivery_id",
                "state",
                "attempts_claimed",
                "send_success",
                "dispatch_allowed",
            }
            or result["contract_version"] != INGRESS
            or result["request_id"] != str(row.request_id)
            or result["delivery_id"] != str(row.delivery_id)
            or result["dispatch_allowed"] is not False
            or type(result["send_success"]) is not bool
            or type(result["attempts_claimed"]) is not int
            or result["attempts_claimed"] not in {0, 1}
            or result["state"]
            not in {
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
        ):
            raise ValueError("Administrative intake unverified")
        state = "bound"
    except Exception:
        state = "uncertain"
    with transaction.atomic():
        row = (
            SamaInvoiceDispatch.objects.select_for_update(of=("self",))
            .select_related("delivery")
            .get(pk=row.pk)
        )
        row.admin_action = {**row.admin_action, "admission_state": state}
        row.save(update_fields=["admin_action"])
        if state == "uncertain" and row.delivery.status == "queued":
            GuestInvoiceDelivery.objects.filter(pk=delivery_id, status="queued").update(
                status="review",
                error_code="invoice_admission_unknown",
            )
    return GuestInvoiceDelivery.objects.get(pk=delivery_id).status
